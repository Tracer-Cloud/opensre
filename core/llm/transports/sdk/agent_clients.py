"""SDK-backed tool-calling LLM clients for the agent ReAct loop.

Supports Anthropic (native + Bedrock), OpenAI-compatible, and subprocess CLI providers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Sequence
from typing import Any

from config.constants.llm import ANTHROPIC_THINKING_BINDING_KEY
from config.llm_models import DEFAULT_MAX_TOKENS
from core.context_budget import strip_internal_message_markers
from core.llm.shared.llm_retry import (
    maybe_raise_credit_exhausted,
    maybe_raise_github_required,
    rate_limit_sleep_seconds,
)
from core.llm.shared.openai_chat_completions import (
    _RETRY_INITIAL_BACKOFF_SEC,
    _RETRY_MAX_ATTEMPTS,
    AGENT_CLIENT_TIMEOUT_SEC,
    OPENAI_SDK_MAX_RETRIES,
    is_exception_named,
)
from core.llm.shared.openai_chat_completions import (
    build_assistant_message as build_openai_compat_assistant_message,
)
from core.llm.shared.openai_chat_completions import (
    build_tool_result_messages as build_openai_compat_tool_result_messages,
)
from core.llm.shared.openai_responses import (
    response_raw_message,
    response_tool_calls,
    responses_input,
    responses_prompt_cache_key,
    responses_tool_specs,
    uses_responses_api,
)
from core.llm.shared.openai_token_limits import completion_token_retry_kwargs
from core.llm.shared.tool_schema_normalize import build_openai_tool_specs
from core.llm.shared.usage import (
    emit_provider_usage,
    extract_cache_tokens,
    extract_reasoning_tokens,
)
from core.llm.transports.sdk.anthropic_cache import (
    cached_system as _anthropic_cached_system,
)
from core.llm.transports.sdk.anthropic_cache import (
    is_cache_unsupported_error as _is_cache_unsupported_error,
)
from core.llm.transports.sdk.anthropic_cache import (
    messages_with_cache as _anthropic_messages_with_cache,
)
from core.llm.transports.sdk.anthropic_cache import (
    replay_stable_blocks as _anthropic_replay_stable_blocks,
)
from core.llm.transports.sdk.anthropic_cache import (
    tools_with_cache as _anthropic_tools_with_cache,
)
from core.llm.transports.sdk.anthropic_deferred_tools import (
    deferred_schema as _anthropic_deferred_schema,
)
from core.llm.transports.sdk.anthropic_deferred_tools import (
    deferred_tool_request as _anthropic_deferred_tool_request,
)
from core.llm.transports.sdk.anthropic_deferred_tools import (
    is_deferred_tools_unsupported_error as _is_deferred_tools_unsupported_error,
)
from core.llm.transports.sdk.anthropic_deferred_tools import (
    supports_deferred_tools as _supports_deferred_tools,
)
from core.llm.transports.sdk.anthropic_thinking import (
    bind_thinking,
    carries_thinking,
    is_thinking_block,
)
from core.llm.transports.sdk.openai_additional_tools import (
    additional_tools_request as _openai_additional_tools_request,
)
from core.llm.transports.sdk.openai_additional_tools import (
    is_additional_tools_unsupported_error as _is_additional_tools_unsupported_error,
)
from core.llm.transports.sdk.request_headers import (
    RequestHeaders,
    http_client_with_request_headers,
    sdk_http_client_kwargs,
)
from core.llm.types import (
    AgentLLMResponse,
    CancelProbe,
    LLMRequestCancelled,
    LLMStreamInterrupted,
    ModelType,
    SchemaDescribedTool,
    TextDeltaCallback,
    ToolCall,
)

logger = logging.getLogger(__name__)


def _raise_if_stopped(should_stop: CancelProbe | None, provider: str) -> None:
    """Raise :class:`LLMRequestCancelled` once the caller's probe says stop."""
    if should_stop is not None and should_stop():
        raise LLMRequestCancelled(f"{provider} request cancelled by the caller")


def _anthropic_tool_schema(tool: Any) -> dict[str, Any]:
    return {
        "type": "custom",
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.public_input_schema,
    }


def _endpoint_tag(base_url: Any) -> str:
    """A short fingerprint of an API endpoint, safe to persist beside recorded messages."""
    return hashlib.sha256(str(base_url or "").encode("utf-8")).hexdigest()[:12]


# Anthropic prompt-caching breakpoint (ephemeral, 5-minute TTL by default).
# Prefix match order is tools → system → messages; mark the last tool loaded up
# front and the system block so ReAct iterations can reuse the stable prefix.
class AnthropicAgentClient:
    """Anthropic client with native tool-calling for the agent loop."""

    provider_name = "Anthropic"
    auth_error_hint = "Check ANTHROPIC_API_KEY."
    # Best-effort prompt caching: a class default so every instance starts
    # marking; flipped to an instance False for the client's lifetime the
    # first time the provider rejects the cache markers with a 400 (e.g.
    # Bedrock-hosted Claude models that predate prompt caching).
    _cache_markers_enabled = True
    # Responses stream by default. Flipped the same way when the provider
    # refuses the streaming endpoint itself (see ``_streaming_refused``).
    _streaming_enabled = True
    # Best-effort deferred tool loading (``anthropic_deferred_tools``), same
    # lifecycle: off for the client's lifetime after a 400 that blames it.
    _deferred_tools_enabled = True
    # ``anthropic-beta`` value a platform needs before it accepts deferred
    # tools and tool references; the first-party API needs none.
    _deferred_tools_beta: str | None = None

    def __init__(
        self,
        model: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        *,
        base_url: str | None = None,
        api_key_env: str = "ANTHROPIC_API_KEY",
        client: Any | None = None,
        credential_resolver: Callable[[str], str] | None = None,
    ) -> None:
        # base_url + api_key_env let a custom-anthropic gateway (Anthropic SDK
        # with a base-URL override) reuse this client. They default to the
        # first-party Anthropic endpoint/key, so existing behavior is unchanged.
        # Only override the hint for a non-default key env so subclasses
        # (e.g. BedrockAgentClient) keep their own class-level auth_error_hint.
        if api_key_env != "ANTHROPIC_API_KEY":
            self.auth_error_hint = f"Check {api_key_env}."
        if client is None:
            from anthropic import Anthropic

            from config.llm_credentials import resolve_env_credential

            resolver = credential_resolver or resolve_env_credential
            api_key = resolver(api_key_env)
            client_kwargs: dict[str, Any] = {
                "api_key": api_key,
                "timeout": AGENT_CLIENT_TIMEOUT_SEC,
            }
            if base_url:
                client_kwargs["base_url"] = base_url
            self._client = Anthropic(**client_kwargs)
        else:
            self._client = client
        self._model = model
        self._max_tokens = max_tokens

    @property
    def model_id(self) -> str | None:
        return self._model

    @property
    def provider_binding(self) -> str:
        """Which client may resend this one's assistant messages verbatim: same endpoint and model.

        A thinking block is readable only by the model that wrote it, as served
        by the platform that served it.
        """
        base_url = getattr(getattr(self, "_client", None), "base_url", "")
        model = getattr(self, "_model", "")
        return f"{self.provider_name.lower()}:{_endpoint_tag(base_url)}:{model}"

    def tool_schemas(self, tools: Sequence[SchemaDescribedTool]) -> list[dict[str, Any]]:
        return [_anthropic_tool_schema(t) for t in tools]

    def deferred_tool_schemas(self, tools: Sequence[SchemaDescribedTool]) -> list[dict[str, Any]]:
        """Declarations of ``tools`` the model loads only when a tool search result references them.

        Appended after :meth:`tool_schemas` for the tools the conversation was
        not shown up front. Empty when this model cannot load tools by
        reference or the provider rejected it, so the request keeps its shape.
        """
        if not (self._deferred_tools_enabled and _supports_deferred_tools(self._model)):
            return []
        return [_anthropic_deferred_schema(_anthropic_tool_schema(t)) for t in tools]

    def describe_image(
        self,
        image_bytes: bytes,
        mimetype: str,
        *,
        prompt: str,
        max_tokens: int,
        timeout: float,
    ) -> str | None:
        """Return a text description of an image via this provider's vision model."""
        import base64

        messages: Any = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mimetype,
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        },
                    },
                ],
            }
        ]
        response = self._client.messages.create(
            model=self._model, max_tokens=max_tokens, timeout=timeout, messages=messages
        )
        parts = [
            block.text
            for block in getattr(response, "content", [])
            if getattr(block, "type", "") == "text" and getattr(block, "text", "")
        ]
        return "\n".join(parts).strip() or None

    def invoke(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        on_text_delta: TextDeltaCallback | None = None,
        should_stop: CancelProbe | None = None,
    ) -> AgentLLMResponse:
        from anthropic import (
            AuthenticationError,
            BadRequestError,
            InternalServerError,
            NotFoundError,
            PermissionDeniedError,
            RateLimitError,
        )

        cache = self._cache_markers_enabled
        stream = self._streaming_enabled
        # Fallback retries resend ``messages`` as given, never this request's
        # copies: a request without deferred tools must not carry references.
        request_messages, request_tools, deferred = _anthropic_deferred_tool_request(
            messages, tools or [], enabled=self._deferred_tools_enabled
        )
        # Thinking blocks whose conversation changed since they were written
        # would be rejected by the API's history-editing check; drop them first.
        # The binding covers the request as sent, tool references included.
        thinking_binding: dict[str, str] | None = None
        if carries_thinking(request_messages):
            request_messages, thinking_binding = bind_thinking(
                request_messages, system=system, tools=request_tools
            )
        clean_messages = strip_internal_message_markers(request_messages)
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "messages": _anthropic_messages_with_cache(clean_messages) if cache else clean_messages,
        }
        if system:
            kwargs["system"] = _anthropic_cached_system(system) if cache else system
        if request_tools:
            kwargs["tools"] = _anthropic_tools_with_cache(request_tools) if cache else request_tools
        if deferred and self._deferred_tools_beta:
            kwargs["extra_headers"] = {"anthropic-beta": self._deferred_tools_beta}

        backoff = _RETRY_INITIAL_BACKOFF_SEC
        last_err: Exception | None = None
        for attempt in range(_RETRY_MAX_ATTEMPTS):
            try:
                response = self._request_message(
                    kwargs, stream=stream, on_text_delta=on_text_delta, should_stop=should_stop
                )
                break
            except (LLMStreamInterrupted, LLMRequestCancelled):
                raise
            except AuthenticationError as err:
                raise RuntimeError(self._authentication_error_message()) from err
            except NotFoundError as err:
                raise RuntimeError(self._model_not_found_error_message()) from err
            except PermissionDeniedError as err:
                if stream and self._streaming_refused(err):
                    # Keyed on how *this* request went out, like the cache
                    # fallback below; the unstreamed retry cannot recurse.
                    self._streaming_enabled = False
                    logger.warning(
                        "%s refused response streaming for model '%s'; sending unstreamed "
                        "requests (no live text while the model answers).",
                        self.provider_name,
                        self._model,
                    )
                    return self.invoke(
                        messages,
                        system=system,
                        tools=tools,
                        on_text_delta=on_text_delta,
                        should_stop=should_stop,
                    )
                raise RuntimeError(self._permission_denied_error_message()) from err
            except BadRequestError as err:
                # Anthropic surfaces "credit balance too low" as HTTP 400;
                # distinguish credit exhaustion (fatal) from real schema
                # errors before wrapping into a generic RuntimeError.
                maybe_raise_credit_exhausted(self.provider_name, err)
                if deferred and _is_deferred_tools_unsupported_error(err):
                    # Same keying as the cache fallback below; checked first
                    # because every model that defers tools also caches.
                    self._deferred_tools_enabled = False
                    logger.warning(
                        "%s model '%s' rejected deferred tool loading; retrying with every "
                        "revealed tool loaded up front (a tool search re-prices the prompt cache).",
                        self.provider_name,
                        self._model,
                    )
                    return self.invoke(
                        messages,
                        system=system,
                        tools=tools,
                        on_text_delta=on_text_delta,
                        should_stop=should_stop,
                    )
                if cache and _is_cache_unsupported_error(err):
                    # Keyed on what *this* request carried, not the shared
                    # flag: a concurrent turn may already have cleared it, and
                    # this request still went out marked. Rebuilding with the
                    # flag off guards the recursion.
                    self._cache_markers_enabled = False
                    logger.warning(
                        "%s model '%s' rejected prompt-cache markers; retrying without "
                        "prompt caching (requests will pay full input price).",
                        self.provider_name,
                        self._model,
                    )
                    return self.invoke(
                        messages,
                        system=system,
                        tools=tools,
                        on_text_delta=on_text_delta,
                        should_stop=should_stop,
                    )
                raise RuntimeError(self._bad_request_error_message(err)) from err
            except RateLimitError as err:
                # OpenAI's insufficient_quota lands here too, dressed as 429
                # with "rate limit" text. Distinguish billing exhaustion
                # (fatal — no retry will help) from transient TPM throttling.
                maybe_raise_credit_exhausted(self.provider_name, err)
                # Transient by definition — back off and retry instead of
                # failing the whole case. Honor ``Retry-After`` when the
                # provider sends one (much tighter than our jittered
                # default, which can be 10x longer than necessary).
                last_err = err
                if attempt == _RETRY_MAX_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"{self.provider_name} rate limit exceeded after "
                        f"{_RETRY_MAX_ATTEMPTS} attempts: {err}"
                    ) from err
                time.sleep(rate_limit_sleep_seconds(err, backoff))
                backoff *= 2
            except InternalServerError as err:
                body = getattr(err, "body", {}) or {}
                if (
                    isinstance(body, dict)
                    and isinstance(body.get("data"), dict)
                    and "model" in body["data"]
                ):
                    raise RuntimeError(
                        f"{self.provider_name} model '{self._model}' is not configured or billing is not enabled: "
                        f"{body.get('message', str(err))}"
                    ) from err
                last_err = err
                if attempt == _RETRY_MAX_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"{self.provider_name} API failed after {_RETRY_MAX_ATTEMPTS} attempts: {err}"
                    ) from err
                time.sleep(backoff)
                backoff *= 2
            except TypeError as err:
                # Anthropic SDK raises TypeError from _validate_headers when the API key is
                # missing or malformed — retrying won't fix a credential problem.
                if "could not resolve authentication" in str(err).lower():
                    raise RuntimeError(self._authentication_error_message()) from err
                last_err = err
                if attempt == _RETRY_MAX_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"{self.provider_name} API failed after {_RETRY_MAX_ATTEMPTS} attempts: {err}"
                    ) from err
                time.sleep(backoff)
                backoff *= 2
            except Exception as err:
                last_err = err
                if attempt == _RETRY_MAX_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"{self.provider_name} API failed after {_RETRY_MAX_ATTEMPTS} attempts: {err}"
                    ) from err
                time.sleep(backoff)
                backoff *= 2
        else:
            raise RuntimeError(f"{self.provider_name} invocation failed") from last_err

        content_blocks = getattr(response, "content", None)
        if not isinstance(content_blocks, list):
            logger.warning(
                "AnthropicAgentClient.invoke: unexpected response type %s — expected Message with .content list",
                type(response).__name__,
            )
            raise RuntimeError(
                f"{self.provider_name} API returned an unexpected response: {type(response).__name__}"
            )

        input_tokens, output_tokens = emit_provider_usage(
            self._model,
            getattr(response, "usage", None),
            input_key="input_tokens",
            output_key="output_tokens",
        )

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in content_blocks:
            block_type = getattr(block, "type", None)
            if block_type == "text":
                text_parts.append(block.text)
            elif block_type == "tool_use":
                tool_calls.append(ToolCall(id=block.id, name=block.name, input=dict(block.input)))

        message_markers: dict[str, Any] = {}
        if any(is_thinking_block(block) for block in content_blocks):
            if thinking_binding is None:
                _sent, thinking_binding = bind_thinking(
                    request_messages, system=system, tools=request_tools
                )
            message_markers[ANTHROPIC_THINKING_BINDING_KEY] = thinking_binding

        cache_read, cache_write = extract_cache_tokens(getattr(response, "usage", None))
        return AgentLLMResponse(
            content="".join(text_parts),
            tool_calls=tool_calls,
            stop_reason=str(getattr(response, "stop_reason", "end_turn")),
            raw_content=content_blocks,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_write,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            message_markers=message_markers,
        )

    def _request_message(
        self,
        kwargs: dict[str, Any],
        *,
        stream: bool,
        on_text_delta: TextDeltaCallback | None,
        should_stop: CancelProbe | None,
    ) -> Any:
        """Send one Messages request and return the complete ``Message``.

        Streamed, text goes to ``on_text_delta`` as it arrives; a failure after
        that raises :class:`LLMStreamInterrupted` with the text delivered so far.
        ``should_stop`` is asked before sending and at every event, so a reply
        still thinking or writing a tool call stops too.
        """
        if not stream:
            return self._client.messages.create(**kwargs)
        _raise_if_stopped(should_stop, self.provider_name)
        delivered: list[str] = []
        try:
            with self._client.messages.stream(**kwargs) as message_stream:
                for event in message_stream:
                    # A stop raises out of the ``with``, which closes the response.
                    _raise_if_stopped(should_stop, self.provider_name)
                    if (
                        event.type == "content_block_delta"
                        and event.delta.type == "text_delta"
                        and event.delta.text
                        and on_text_delta is not None
                    ):
                        delivered.append(event.delta.text)
                        on_text_delta(event.delta.text)
                return message_stream.get_final_message()
        except LLMRequestCancelled:
            raise
        except Exception as err:
            if not delivered:
                raise
            raise LLMStreamInterrupted(
                f"{self.provider_name} response stream failed after output began: {err}",
                partial_text="".join(delivered),
            ) from err

    def _streaming_refused(self, err: Exception) -> bool:
        """Whether a permission error refuses the streaming endpoint, not the model."""
        _ = err
        return False

    @staticmethod
    def build_tool_result_message(tool_calls: list[ToolCall], results: list[Any]) -> dict[str, Any]:
        """Build the Anthropic tool_result user message for one round of tool calls."""
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tc.id,
                    "content": json.dumps(result, default=str),
                }
                for tc, result in zip(tool_calls, results)
            ],
        }

    @staticmethod
    def build_assistant_message(raw_content: Any) -> dict[str, Any]:
        """Build the assistant message preserving full Anthropic content blocks.

        Text and tool-use blocks take the shape a later turn's replay rebuilds
        them in, so the history it resends matches this request's cached prefix;
        every other block (thinking, server tools) is echoed as the API sent it.
        """
        if not isinstance(raw_content, list):
            return {"role": "assistant", "content": raw_content}
        return {"role": "assistant", "content": _anthropic_replay_stable_blocks(raw_content)}

    def _authentication_error_message(self) -> str:
        return f"{self.provider_name} authentication failed. {self.auth_error_hint}"

    def _model_not_found_error_message(self) -> str:
        return f"{self.provider_name} model '{self._model}' not found."

    def _permission_denied_error_message(self) -> str:
        return f"{self.provider_name} API access denied. Check your API key permissions."

    def _bad_request_error_message(self, err: Any) -> str:
        return f"{self.provider_name} request rejected (HTTP 400): {err.message}"


class BedrockAgentClient(AnthropicAgentClient):
    """Bedrock-backed client using AnthropicBedrock SDK."""

    provider_name = "Bedrock"
    auth_error_hint = (
        "Check AWS credentials (for example AWS_PROFILE, AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, "
        "or instance role) and AWS_REGION/AWS_DEFAULT_REGION."
    )
    # Bedrock InvokeModel accepts deferred tools and tool references only
    # under this beta; the SDK moves the header into the body's anthropic_beta.
    _deferred_tools_beta = "tool-search-tool-2025-10-19"

    def __init__(self, model: str, max_tokens: int = DEFAULT_MAX_TOKENS) -> None:
        from anthropic import AnthropicBedrock

        region = (os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "").strip()
        if not region:
            raise RuntimeError("Bedrock requires AWS_REGION or AWS_DEFAULT_REGION to be set.")

        bedrock_client = AnthropicBedrock(
            aws_region=region,
            timeout=AGENT_CLIENT_TIMEOUT_SEC,
        )
        super().__init__(model=model, max_tokens=max_tokens, client=bedrock_client)

    def _streaming_refused(self, err: Exception) -> bool:
        # IAM grants bedrock:InvokeModel and bedrock:InvokeModelWithResponseStream
        # separately; a policy with only the first can still answer unstreamed.
        return "InvokeModelWithResponseStream" in str(err)

    def _permission_denied_error_message(self) -> str:
        return (
            f"Bedrock model '{self._model}' is not available for your account. "
            "Check Bedrock model access in the configured AWS region, AWS Marketplace "
            "subscription/payment setup, and IAM permissions including "
            "aws-marketplace:ViewSubscriptions and aws-marketplace:Subscribe."
        )

    def _bad_request_error_message(self, err: Any) -> str:
        err_str = str(err)
        if "on-demand throughput" in err_str or "inference profile" in err_str.lower():
            return (
                f"Bedrock model '{self._model}' requires a cross-region inference profile. "
                f"Try prefixing with 'us.' (e.g. 'us.{self._model}') and update "
                "BEDROCK_REASONING_MODEL or BEDROCK_TOOLCALL_MODEL."
            )
        return f"{self.provider_name} request rejected (HTTP 400): {err.message}"


class BedrockConverseAgentClient:
    """Bedrock tool-calling client using the boto3 Converse API (non-Anthropic models)."""

    provider_name = "Bedrock"

    def __init__(self, model: str, max_tokens: int = DEFAULT_MAX_TOKENS) -> None:
        import boto3

        from core.llm.transports.sdk.bedrock_converse import require_aws_region

        self._model = model
        self._max_tokens = max_tokens
        region = require_aws_region()
        self._boto3_client = boto3.client("bedrock-runtime", region_name=region)

    @property
    def model_id(self) -> str | None:
        return self._model

    def tool_schemas(self, tools: Sequence[SchemaDescribedTool]) -> list[dict[str, Any]]:
        from core.llm.transports.sdk.bedrock_converse import build_converse_tool_specs

        return build_converse_tool_specs(tools)

    def invoke(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        on_text_delta: TextDeltaCallback | None = None,
        should_stop: CancelProbe | None = None,
    ) -> AgentLLMResponse:
        # Converse is not streamed (ConverseStream is a separate API); the
        # caller sees the whole reply when it completes, and a cancel waits too.
        _ = (on_text_delta, should_stop)
        import botocore.exceptions

        from core.llm.transports.sdk.bedrock_converse import (
            is_non_retryable_bedrock_code,
            map_bedrock_client_error,
            parse_converse_output,
            to_converse_messages,
        )
        from infrastructure.safety.guardrails.apply import apply_guardrails_to_converse_payload
        from infrastructure.safety.guardrails.evaluator import GuardrailBlockedError

        converse_messages = to_converse_messages(strip_internal_message_markers(messages))
        converse_messages, system = apply_guardrails_to_converse_payload(
            messages=converse_messages,
            system=system,
        )

        kwargs: dict[str, Any] = {
            "modelId": self._model,
            "inferenceConfig": {"maxTokens": self._max_tokens},
            "messages": converse_messages,
        }
        if system:
            kwargs["system"] = [{"text": system}]
        if tools:
            kwargs["toolConfig"] = {"tools": tools}

        backoff = _RETRY_INITIAL_BACKOFF_SEC
        response: dict[str, Any] | None = None
        last_err: Exception | None = None
        for attempt in range(_RETRY_MAX_ATTEMPTS):
            try:
                response = self._boto3_client.converse(**kwargs)
                break
            except GuardrailBlockedError:
                raise
            except botocore.exceptions.ClientError as err:
                code = err.response.get("Error", {}).get("Code", "")
                if is_non_retryable_bedrock_code(code):
                    raise map_bedrock_client_error(self._model, err) from err
                if attempt == _RETRY_MAX_ATTEMPTS - 1:
                    raise map_bedrock_client_error(self._model, err) from err
                last_err = err
                time.sleep(backoff)
                backoff *= 2
            except Exception as err:
                if attempt == _RETRY_MAX_ATTEMPTS - 1:
                    raise RuntimeError(f"Bedrock API request failed: {err}") from err
                last_err = err
                time.sleep(backoff)
                backoff *= 2
        else:
            raise RuntimeError("Bedrock invocation failed without a concrete error") from last_err

        if response is None:
            raise RuntimeError("Bedrock invocation failed without a response") from last_err

        input_tokens, output_tokens = emit_provider_usage(
            self._model,
            response.get("usage"),
            input_key="inputTokens",
            output_key="outputTokens",
        )

        content, raw_tool_calls, stop_reason, raw_message = parse_converse_output(response)
        tool_calls = [
            ToolCall(id=tool_id, name=name, input=inputs)
            for tool_id, name, inputs in raw_tool_calls
        ]
        return AgentLLMResponse(
            content=content,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            raw_content=raw_message,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    @staticmethod
    def build_tool_result_message(tool_calls: list[ToolCall], results: list[Any]) -> dict[str, Any]:
        from core.llm.transports.sdk.bedrock_converse import build_tool_result_message as _build

        return _build(tool_calls, results)

    @staticmethod
    def build_assistant_message(raw_content: Any) -> dict[str, Any]:
        """Preserve the full Converse assistant ``output.message`` for the next turn."""
        if not isinstance(raw_content, dict):
            return {"role": "assistant", "content": []}
        return raw_content


_OPENAI_O_SERIES_RE = re.compile(r"(?:^|[^A-Za-z0-9])o\d", re.IGNORECASE)
_OPENAI_GPT5_PLUS_RE = re.compile(r"(?:^|[^A-Za-z0-9])gpt-[56]", re.IGNORECASE)


def _supports_openai_parallel_tool_calls_param(api_key_env: str) -> bool:
    """Return whether this client targets OpenAI's native chat-completions API."""
    return api_key_env == "OPENAI_API_KEY"


def _streams_tool_calls(api_key_env: str) -> bool:
    """Return whether this client's endpoint streams tool calls in OpenAI's own shape.

    OpenAI itself, directly or through the OpenSRE hosted route. Compatible
    providers differ in streamed tool-call deltas and in provider fields (e.g.
    Gemini's ``thought_signature``) that the unstreamed replay keeps verbatim.
    """
    return api_key_env == "OPENAI_API_KEY"


def _openai_max_token_kwarg(model: str) -> str:
    # OpenAI o-series (o1, o3, o4-mini, …) and gpt-5/gpt-6 series reject max_tokens.
    # O-series: matches a bare ``o<digit>`` token at the start of the name or
    # following a non-alphanumeric separator, so vendor-prefixed routes
    # (``openai/o4-mini``, ``azure/o3``) and custom deployments are detected.
    # gpt-5/gpt-6: matches ``gpt-5``/``gpt-6`` at the start or after a separator,
    # covering gpt-5, gpt-5o, gpt-5o-mini, gpt-6, gpt-6-luna and future variants.
    if _OPENAI_O_SERIES_RE.search(model) or _OPENAI_GPT5_PLUS_RE.search(model):
        return "max_completion_tokens"
    return "max_tokens"


# .title() breaks brand names with an internal capital letter (e.g.
# "OPENAI_API_KEY" -> "Openai" instead of "OpenAI"). Override just the
# providers this class is actually constructed with (see
# core/llm/providers/openai_compat_providers.py) where that happens.
_PROVIDER_LABEL_OVERRIDES = {
    "OPENAI_API_KEY": "OpenAI",
    "OPENROUTER_API_KEY": "OpenRouter",
    "TRUSTEDROUTER_API_KEY": "TrustedRouter",
    "MINIMAX_API_KEY": "MiniMax",
}


# A minimal Responses payload with each output item type the agent reads, so
# ``prewarm`` builds the same model classes the first real response needs.
_PREWARM_RESPONSE: dict[str, Any] = {
    "id": "resp_prewarm",
    "object": "response",
    "created_at": 0,
    "model": "prewarm",
    "status": "completed",
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "tools": [],
    "output": [
        {"type": "reasoning", "id": "rs_prewarm", "summary": []},
        {
            "type": "message",
            "id": "msg_prewarm",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "", "annotations": []}],
        },
        {
            "type": "function_call",
            "id": "fc_prewarm",
            "call_id": "call_prewarm",
            "name": "prewarm",
            "arguments": "{}",
            "status": "completed",
        },
    ],
    "usage": {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    },
}


class OpenAIAgentClient:
    """OpenAI-compatible client with tool-calling for the agent loop."""

    # Best-effort loading of revealed tools from the conversation
    # (``openai_additional_tools``): a class default so every instance starts
    # with it, flipped to an instance False for the client's lifetime the first
    # time the provider rejects the item with a 400.
    _additional_tools_enabled = True

    def __init__(
        self,
        model: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        base_url: str | None = None,
        api_key_env: str = "OPENAI_API_KEY",
        api_key_default: str = "",
        credential_resolver: Callable[[str], str] | None = None,
        request_headers: RequestHeaders | None = None,
    ) -> None:
        from config.llm_credentials import resolve_env_credential

        resolver = credential_resolver or resolve_env_credential
        self._credential_resolver = resolver
        self._api_key_default = api_key_default
        self._base_url = base_url
        self._api_key_env = api_key_env
        self._api_key = ""
        self._http_client = http_client_with_request_headers(request_headers)
        self._client: Any = None
        self._model = model
        self._max_tokens = max_tokens
        self._ensure_client()

    def _ensure_client(self) -> None:
        """Refresh the SDK client when the account token rotates."""
        from openai import OpenAI

        resolver = getattr(self, "_credential_resolver", None)
        if resolver is None:
            return
        api_key = resolver(self._api_key_env) or self._api_key_default
        if not api_key:
            raise RuntimeError(
                "Missing LLM credentials. Sign in with `opensre account login` "
                f"or set {self._api_key_env}."
            )
        if self._client is None or api_key != self._api_key:
            self._api_key = api_key
            self._client = OpenAI(
                api_key=api_key,
                base_url=self._base_url,
                timeout=AGENT_CLIENT_TIMEOUT_SEC,
                max_retries=OPENAI_SDK_MAX_RETRIES,
                **sdk_http_client_kwargs(getattr(self, "_http_client", None)),
            )

    @property
    def model_id(self) -> str | None:
        return self._model

    @property
    def provider_binding(self) -> str | None:
        """Which client may resend this one's assistant messages verbatim, or ``None``.

        Only official OpenAI (or the OpenSRE hosted route), whose message shapes
        are known: a Responses message carries reasoning items of the model that
        wrote it, a Chat Completions message the call arguments exactly as the
        model wrote them. Other OpenAI-compatible providers replay earlier turns
        rebuilt from text and calls.
        """
        api_key_env = str(getattr(self, "_api_key_env", "OPENAI_API_KEY"))
        if api_key_env != "OPENAI_API_KEY":
            return None
        model = str(getattr(self, "_model", ""))
        api = "responses" if uses_responses_api(model, api_key_env) else "chat"
        return f"openai-{api}:{_endpoint_tag(getattr(self, '_base_url', None))}:{model}"

    @property
    def _provider_label(self) -> str:
        api_key_env = str(getattr(self, "_api_key_env", "OPENAI_API_KEY"))
        override = _PROVIDER_LABEL_OVERRIDES.get(api_key_env)
        if override:
            return override
        return api_key_env.removesuffix("_API_KEY").replace("_", " ").title()

    def prewarm(self) -> None:
        """Load what the first request would otherwise load inline, without a request.

        The SDK imports its endpoint resource and builds its response models
        lazily, on the first call. Hosts run this in the background while the
        user is still choosing, so the first model call does not pay for it.
        """
        self._ensure_client()
        api_key_env = str(getattr(self, "_api_key_env", "OPENAI_API_KEY"))
        if uses_responses_api(self._model, api_key_env):
            from openai.types.responses import Response

            _ = self._client.responses
            # Validation builds the nested output and usage models a real response needs.
            try:
                Response.model_validate(_PREWARM_RESPONSE)
            except ValueError:
                Response.model_construct(**_PREWARM_RESPONSE)
        else:
            _ = self._client.chat.completions

    def tool_schemas(self, tools: Sequence[SchemaDescribedTool]) -> list[dict[str, Any]]:
        return build_openai_tool_specs(tools)

    def describe_image(
        self,
        image_bytes: bytes,
        mimetype: str,
        *,
        prompt: str,
        max_tokens: int,
        timeout: float,
    ) -> str | None:
        """Return a text description of an image via this provider's vision model."""
        import base64

        from core.llm.hosted_credits import admit_hosted_credits

        admit_hosted_credits()
        self._ensure_client()
        data_url = f"data:{mimetype};base64,{base64.b64encode(image_bytes).decode('ascii')}"
        messages: Any = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ]
        response = self._client.chat.completions.create(
            model=self._model, max_tokens=max_tokens, timeout=timeout, messages=messages
        )
        choices = getattr(response, "choices", [])
        if not choices:
            return None
        content = getattr(choices[0].message, "content", "") or ""
        return content.strip() or None

    def invoke(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        on_text_delta: TextDeltaCallback | None = None,
        should_stop: CancelProbe | None = None,
    ) -> AgentLLMResponse:
        from core.llm.hosted_credits import admit_hosted_credits

        admit_hosted_credits()
        from openai import (
            AuthenticationError,
            BadRequestError,
            NotFoundError,
            PermissionDeniedError,
            RateLimitError,
        )

        self._ensure_client()
        msgs = strip_internal_message_markers(messages)
        if system:
            msgs = [{"role": "system", "content": system}] + msgs

        api_key_env = str(getattr(self, "_api_key_env", "OPENAI_API_KEY"))
        use_responses = uses_responses_api(self._model, api_key_env)
        # Whether this request loads revealed tools from the conversation.
        loads_revealed_tools = False
        if use_responses:
            input_items, request_tools, loads_revealed_tools = _openai_additional_tools_request(
                responses_input(msgs),
                responses_tool_specs(tools or []),
                enabled=self._additional_tools_enabled,
            )
            kwargs: dict[str, Any] = {
                "model": self._model,
                "max_output_tokens": self._max_tokens,
                "input": input_items,
            }
            if system:
                kwargs["prompt_cache_key"] = responses_prompt_cache_key(system)
            if request_tools:
                kwargs["tools"] = request_tools
                kwargs["tool_choice"] = "auto"
                kwargs["parallel_tool_calls"] = True
            from config.llm_reasoning_effort import resolve_reasoning_effort

            reasoning_effort = resolve_reasoning_effort(self._model)
            if reasoning_effort is not None:
                kwargs["reasoning"] = {"effort": reasoning_effort}
        else:
            kwargs = {
                "model": self._model,
                _openai_max_token_kwarg(self._model): self._max_tokens,
                "messages": msgs,
            }
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"
                if _supports_openai_parallel_tool_calls_param(api_key_env):
                    kwargs["parallel_tool_calls"] = True
        # Streamed only for a caller that takes the text, on an endpoint whose
        # streamed tool calls match what the unstreamed path returns.
        stream_to = on_text_delta if _streams_tool_calls(api_key_env) else None

        backoff = _RETRY_INITIAL_BACKOFF_SEC
        last_err: Exception | None = None
        attempt = 0
        while attempt < _RETRY_MAX_ATTEMPTS:
            try:
                response = self._request_completion(
                    kwargs,
                    use_responses=use_responses,
                    on_text_delta=stream_to,
                    should_stop=should_stop,
                )
                break
            except (LLMStreamInterrupted, LLMRequestCancelled):
                raise
            except AuthenticationError as err:
                raise RuntimeError(f"{self._provider_label} authentication failed.") from err
            except NotFoundError as err:
                raise RuntimeError(
                    f"{self._provider_label} model '{self._model}' not found."
                ) from err
            except BadRequestError as err:
                retry = completion_token_retry_kwargs(kwargs, err)
                if retry is not None:
                    kwargs = retry
                    continue
                if loads_revealed_tools and _is_additional_tools_unsupported_error(err):
                    # Keyed on what *this* request carried, not the shared flag:
                    # a concurrent turn may already have cleared it. The resend
                    # carries no item, so it cannot come back here.
                    self._additional_tools_enabled = False
                    loads_revealed_tools = False
                    logger.warning(
                        "%s model '%s' rejected tools loaded from the conversation; retrying "
                        "with every revealed tool in the tools list (a tool search re-prices "
                        "the prompt cache).",
                        self._provider_label,
                        self._model,
                    )
                    kwargs = {
                        **kwargs,
                        "input": responses_input(msgs),
                        "tools": responses_tool_specs(tools or []),
                    }
                    continue
                # Some providers (or proxies) surface insufficient_quota as
                # 400 — distinguish before the generic wrap.
                maybe_raise_credit_exhausted(self._provider_label, err)
                raise RuntimeError(f"{self._provider_label} request rejected: {err}") from err
            except RateLimitError as err:
                attempt += 1
                # OpenAI returns insufficient_quota as HTTP 429 with body
                # text "You exceeded your current quota". Halt rather than
                # burning retries on a dead account.
                maybe_raise_credit_exhausted(self._provider_label, err)
                # Transient by definition — back off and retry instead of
                # failing the whole cell. OpenAI's body usually carries a
                # tight hint like ``"Please try again in 94ms"``; honor it
                # when present instead of waiting our deterministic backoff
                # (matters most on tight tiers like gpt-4o's 30k TPM).
                last_err = err
                if attempt == _RETRY_MAX_ATTEMPTS:
                    raise RuntimeError(
                        f"{self._provider_label} rate limit exceeded after "
                        f"{_RETRY_MAX_ATTEMPTS} attempts: {err}"
                    ) from err
                time.sleep(rate_limit_sleep_seconds(err, backoff))
                backoff *= 2
            except PermissionDeniedError as err:
                maybe_raise_github_required(err)
                raise RuntimeError(f"{self._provider_label} request forbidden: {err}") from err
            except Exception as err:
                attempt += 1
                if is_exception_named(err, "APITimeoutError"):
                    # Not retried: the request already ran upstream and was billed.
                    raise RuntimeError(f"{self._provider_label} request timed out: {err}") from err
                maybe_raise_credit_exhausted(self._provider_label, err)
                last_err = err
                if attempt == _RETRY_MAX_ATTEMPTS:
                    raise RuntimeError(f"{self._provider_label} API failed: {err}") from err
                time.sleep(backoff)
                backoff *= 2
        else:
            raise RuntimeError(f"{self._provider_label} invocation failed") from last_err

        if use_responses:
            input_tokens, output_tokens = emit_provider_usage(
                self._model,
                getattr(response, "usage", None),
                input_key="input_tokens",
                output_key="output_tokens",
            )
            responses_tool_calls = response_tool_calls(response)
            usage = getattr(response, "usage", None)
            cache_read, cache_write = extract_cache_tokens(usage)
            return AgentLLMResponse(
                content=str(getattr(response, "output_text", "") or ""),
                tool_calls=responses_tool_calls,
                stop_reason="tool_calls" if responses_tool_calls else "stop",
                raw_content=response_raw_message(response),
                cache_read_tokens=cache_read,
                cache_creation_tokens=cache_write,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reasoning_tokens=extract_reasoning_tokens(usage),
            )

        if not hasattr(response, "choices") or not response.choices:
            raise RuntimeError(
                f"{self._provider_label} API returned an unexpected response: "
                f"{type(response).__name__}"
            )
        input_tokens, output_tokens = emit_provider_usage(
            self._model,
            getattr(response, "usage", None),
            input_key="prompt_tokens",
            output_key="completion_tokens",
        )
        usage = getattr(response, "usage", None)
        cache_read, cache_write = extract_cache_tokens(usage)
        choice = response.choices[0]
        msg = choice.message
        content = msg.content or ""
        stop_reason = choice.finish_reason or "stop"

        tool_calls: list[ToolCall] = []
        for tc in msg.tool_calls or []:
            try:
                input_dict = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                input_dict = {}
            tool_calls.append(ToolCall(id=tc.id, name=tc.function.name, input=input_dict))

        # Preserve the raw API message so provider-specific fields (e.g. Gemini
        # thought_signature in tool_calls) survive into the next conversation turn.
        # exclude_none=True strips null fields (refusal, audio, function_call …)
        # that strict OpenAI-compatible endpoints may reject on replay.
        raw_message = msg.model_dump(exclude_none=True)
        if stream_to is not None:
            # A streamed tool call keeps the delta ``index`` it was assembled
            # by. The unstreamed reply has none, and this message is replayed.
            for raw_call in raw_message.get("tool_calls") or []:
                raw_call.pop("index", None)
        return AgentLLMResponse(
            content=content,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            raw_content=raw_message,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_write,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=extract_reasoning_tokens(usage),
        )

    def _request_completion(
        self,
        kwargs: dict[str, Any],
        *,
        use_responses: bool,
        on_text_delta: TextDeltaCallback | None,
        should_stop: CancelProbe | None,
    ) -> Any:
        """Send one request and return the complete response object.

        With ``on_text_delta`` the request streams and text goes to it as it
        arrives; a failure after that raises :class:`LLMStreamInterrupted`.
        A streamed request asks ``should_stop`` before sending and at every event.
        """
        if on_text_delta is None:
            if use_responses:
                return self._client.responses.create(**kwargs)
            return self._client.chat.completions.create(**kwargs)
        _raise_if_stopped(should_stop, self._provider_label)
        delivered: list[str] = []
        try:
            if use_responses:
                with self._client.responses.stream(**kwargs) as events:
                    for event in events:
                        _raise_if_stopped(should_stop, self._provider_label)
                        if event.type == "response.output_text.delta" and event.delta:
                            delivered.append(event.delta)
                            on_text_delta(event.delta)
                    return events.get_final_response()
            from openai.lib.streaming.chat import ChatCompletionStreamState

            state = ChatCompletionStreamState()
            with self._client.chat.completions.create(
                **kwargs, stream=True, stream_options={"include_usage": True}
            ) as chunks:
                for chunk in chunks:
                    _raise_if_stopped(should_stop, self._provider_label)
                    state.handle_chunk(chunk)
                    for choice in chunk.choices:
                        if choice.delta.content:
                            delivered.append(choice.delta.content)
                            on_text_delta(choice.delta.content)
            # The snapshot, not ``get_final_completion()``: that raises on a
            # length-truncated reply, which the unstreamed path returns as-is.
            return state.current_completion_snapshot
        except LLMRequestCancelled:
            raise
        except Exception as err:
            if not delivered:
                raise
            raise LLMStreamInterrupted(
                f"{self._provider_label} response stream failed after output began: {err}",
                partial_text="".join(delivered),
            ) from err

    @staticmethod
    def build_tool_result_message(tool_calls: list[ToolCall], results: list[Any]) -> dict[str, Any]:
        raise NotImplementedError("OpenAI tool results must be appended as separate messages")

    build_tool_result_messages = staticmethod(build_openai_compat_tool_result_messages)
    build_assistant_message = staticmethod(build_openai_compat_assistant_message)


class CLIBackedAgentClient:
    """Tool-calling wrapper for subprocess CLI providers (codex, claude-code, etc.).

    CLI adapters don't expose a native tool-calling API. This client implements
    the agent's ReAct interface by embedding tool schemas in the
    prompt as JSON and parsing the model's text response for tool call JSON.
    Each invoke flattens the full conversation history into a single stdin prompt.
    """

    _TOOL_CALL_INSTRUCTION = (
        "You are a tool-calling adapter for the current OpenSRE phase. Follow the "
        "System instructions and choose the appropriate available tool. On each "
        "turn respond with EITHER:\n"
        '  (a) A JSON object: {"tool_calls": [{"id": "<unique_id>", "name": "<tool>",'
        ' "input": {<args>}}]}\n'
        "  (b) A concise plain-text final answer only after tool use is complete "
        "or when no suitable tool exists.\n"
        "Respond with JSON only when calling tools; respond with plain text only "
        "for the final answer."
    )

    def __init__(self, adapter: Any, *, model: str | None = None) -> None:
        from infrastructure.harness_providers import build_cli_client

        self._adapter = adapter
        self._model = model
        # Reuse one client so any probe cache in the CLI backend applies across
        # ReAct iterations instead of re-probing every invoke.
        self._cli_client = build_cli_client(
            adapter,
            model=self._model,
            model_type=ModelType.TOOLCALL,
        )

    @property
    def model_id(self) -> str | None:
        return self._model

    def tool_schemas(self, tools: Sequence[SchemaDescribedTool]) -> list[dict[str, Any]]:
        # ``public_input_schema``, not ``input_schema``: injected parameters
        # (credentials, endpoints) are pruned from what the model is shown. The
        # other clients already did this; this one did not, so on a CLI-backed
        # model a tool advertised its own ``github_token`` as fillable.
        return [
            {"name": t.name, "description": t.description, "input_schema": t.public_input_schema}
            for t in tools
        ]

    def invoke(
        self,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        on_text_delta: TextDeltaCallback | None = None,
        should_stop: CancelProbe | None = None,
    ) -> AgentLLMResponse:
        # Not streamed: a reply is parsed as a tool call or as text only once
        # the subprocess finishes, so partial output could be tool-call JSON.
        _ = (on_text_delta, should_stop)
        from infrastructure.harness_providers import flatten_cli_messages_to_prompt

        tool_block = ""
        if tools:
            tool_lines = json.dumps(tools, indent=2)
            tool_block = f"\n\nAvailable tools (JSON schema):\n{tool_lines}\n"

        system_block = f"System: {system}\n" if system else ""
        instruction = self._TOOL_CALL_INSTRUCTION + tool_block
        prompt = f"{system_block}{instruction}\n\n{flatten_cli_messages_to_prompt(messages)}"

        text = self._cli_client.invoke(prompt).content.strip()

        # Try to parse a JSON tool call response.
        tool_calls: list[ToolCall] = []
        parsed_json = _try_parse_tool_call_json(text)
        if parsed_json is not None:
            raw_calls = parsed_json.get("tool_calls")
            if isinstance(raw_calls, list):
                for i, tc in enumerate(raw_calls):
                    if not isinstance(tc, dict):
                        continue
                    name = tc.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    tool_calls.append(
                        ToolCall(
                            id=str(tc.get("id") or f"call_{i}"),
                            name=name.strip(),
                            input=_cli_tool_call_input(tc),
                        )
                    )
            content = "" if tool_calls else text
        else:
            content = text

        return AgentLLMResponse(
            content=content,
            tool_calls=tool_calls,
            stop_reason="tool_use" if tool_calls else "end_turn",
            raw_content=None,  # None so _build_assistant_msg falls through to build_assistant_message
        )

    @staticmethod
    def build_tool_result_message(tool_calls: list[ToolCall], results: list[Any]) -> dict[str, Any]:
        parts = [
            f"Tool result for {tc.name} (id={tc.id}): {json.dumps(result, default=str)}"
            for tc, result in zip(tool_calls, results)
        ]
        return {"role": "user", "content": "\n".join(parts)}

    @staticmethod
    def build_assistant_message(content: str, tool_calls: list[ToolCall]) -> dict[str, Any]:
        """Match OpenAIAgentClient signature; embed tool JSON in content for CLI history."""
        if tool_calls:
            payload = {
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "input": tc.input} for tc in tool_calls
                ]
            }
            tool_json = json.dumps(payload)
            if content.strip():
                return {"role": "assistant", "content": f"{content.strip()}\n\n{tool_json}"}
            return {"role": "assistant", "content": tool_json}
        return {"role": "assistant", "content": content}


def _cli_tool_call_input(call: dict[str, Any]) -> dict[str, Any]:
    """The argument object of one CLI-emitted tool call.

    The instruction asks for ``input`` as an object, but CLI models trained on
    OpenAI function calling often write ``arguments`` and/or a JSON-encoded
    string. Both are envelope fields, never tool arguments, so reading them is
    unambiguous; anything else stays ``{}`` and fails validation as before.
    """
    for key in ("input", "arguments"):
        raw = call.get(key)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw) if raw.strip() else None
            except json.JSONDecodeError:
                raw = None
        if isinstance(raw, dict):
            return raw
    return {}


def _try_parse_tool_call_json(text: str) -> dict[str, Any] | None:
    """Return parsed JSON dict if *text* contains a tool_calls JSON object.

    Every fenced block is tried in order, then the whole reply, so an earlier
    non-tool-call fence (a shell command or plan) cannot hide a later one.
    """
    cleaned = text.strip()
    for body in re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned):
        parsed = _first_tool_call_object(body)
        if parsed is not None:
            return parsed
    return _first_tool_call_object(cleaned)


def _first_tool_call_object(candidate: str) -> dict[str, Any] | None:
    """Return the first tool_calls dict in *candidate*, or ``None``.

    Uses :meth:`json.JSONDecoder.raw_decode` so a single JSON value is parsed
    without a greedy ``{...}`` span swallowing trailing brace-containing prose and
    breaking :func:`json.loads`.
    """
    candidate = candidate.strip()
    if not candidate:
        return None

    decoder = json.JSONDecoder()

    def _decode_at(idx: int) -> dict[str, Any] | None:
        try:
            payload, _end = decoder.raw_decode(candidate, idx)
        except json.JSONDecodeError:
            return None
        if isinstance(payload, dict) and "tool_calls" in payload:
            return payload
        return None

    # Fast path: candidate is pure JSON (the preferred model behavior).
    parsed = _decode_at(0)
    if parsed is not None:
        return parsed

    # Recovery path: some CLI models prepend unfenced prose before the JSON
    # object. Scan object starts and accept the first dict that contains
    # "tool_calls". Skip index 0 because the fast path already attempted it.
    for match in re.finditer(r"\{", candidate):
        if match.start() == 0:
            continue
        parsed = _decode_at(match.start())
        if parsed is not None:
            return parsed

    return None
