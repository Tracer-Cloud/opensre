"""Tests for the wizard's interactive model selection prompt."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from surfaces.cli.wizard import components, flow
from surfaces.shared.llm_setup.catalog import PROVIDER_BY_VALUE


def _wire_prompts(
    monkeypatch: pytest.MonkeyPatch,
    select_values: list[str],
    text_values: list[str] | None = None,
) -> None:
    select_iter = iter(select_values)
    text_iter = iter(text_values or [])

    def _mock_select(*_args: Any, **_kwargs: Any) -> Any:
        m = MagicMock()
        m.ask.return_value = next(select_iter)
        return m

    def _mock_text(*_args: Any, **_kwargs: Any) -> Any:
        m = MagicMock()
        m.ask.return_value = next(text_iter)
        return m

    monkeypatch.setattr(components, "select_prompt", _mock_select)
    monkeypatch.setattr(flow.questionary, "text", _mock_text)


def test_choose_model_returns_curated_default(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = PROVIDER_BY_VALUE["anthropic"]
    _wire_prompts(monkeypatch, select_values=[provider.default_model])

    model = components.choose_model(provider, default=provider.default_model)

    assert model == provider.default_model


def test_choose_model_offers_full_curated_list(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = PROVIDER_BY_VALUE["openai"]

    captured: dict[str, list[str]] = {}

    def _mock_select(_prompt: str, choices: list[Any], **_kwargs: Any) -> Any:
        captured["values"] = [c.value for c in choices]
        m = MagicMock()
        m.ask.return_value = provider.default_model
        return m

    monkeypatch.setattr(components, "select_prompt", _mock_select)

    components.choose_model(provider, default="")

    expected_curated = [opt.value for opt in provider.models]
    assert captured["values"][:-1] == expected_curated
    assert captured["values"][-1] == components.CUSTOM_MODEL_SENTINEL


def test_choose_model_preserves_saved_model_not_in_curated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = PROVIDER_BY_VALUE["openai"]

    captured: dict[str, list[str]] = {}

    def _mock_select(_prompt: str, choices: list[Any], **_kwargs: Any) -> Any:
        captured["values"] = [c.value for c in choices]
        m = MagicMock()
        m.ask.return_value = "my-tuned-gpt"
        return m

    monkeypatch.setattr(components, "select_prompt", _mock_select)

    model = components.choose_model(provider, default="my-tuned-gpt")

    assert model == "my-tuned-gpt"
    assert "my-tuned-gpt" in captured["values"]


def test_choose_model_accepts_custom_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = PROVIDER_BY_VALUE["anthropic"]
    _wire_prompts(
        monkeypatch,
        select_values=[components.CUSTOM_MODEL_SENTINEL],
        text_values=["claude-future-preview"],
    )

    model = components.choose_model(provider, default=provider.default_model)

    assert model == "claude-future-preview"


def test_choose_model_works_for_cli_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI providers (codex, claude-code, etc.) use the same curated picker."""
    provider = PROVIDER_BY_VALUE["codex"]
    _wire_prompts(monkeypatch, select_values=["gpt-5.4"])

    model = components.choose_model(provider, default="")

    assert model == "gpt-5.4"


def test_kimi_picker_offers_the_cli_default_and_a_custom_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Kimi's ``-m`` takes an alias from the user's own ``config.toml``, so a fixed
    # name makes onboarding write a model the CLI refuses unless that user defined it.
    provider = PROVIDER_BY_VALUE["kimi"]
    offered: list[str] = []

    def _mock_select(_prompt: str, choices: list[Any], **_kwargs: Any) -> Any:
        offered.extend(choice.value for choice in choices)
        m = MagicMock()
        m.ask.return_value = components.CUSTOM_MODEL_SENTINEL
        return m

    def _mock_text(*_args: Any, **_kwargs: Any) -> Any:
        m = MagicMock()
        m.ask.return_value = "kimi-code/kimi-for-coding"
        return m

    monkeypatch.setattr(components, "select_prompt", _mock_select)
    monkeypatch.setattr(flow.questionary, "text", _mock_text)

    model = components.choose_model(provider, default="")

    assert offered == ["", components.CUSTOM_MODEL_SENTINEL]
    assert model == "kimi-code/kimi-for-coding"


class TestGpt56CatalogPresence:
    """The onboarding picker must offer Sol / Terra / Luna (#3931)."""

    @pytest.mark.parametrize("model", ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"])
    def test_openai_picker_lists_every_tier(self, model: str) -> None:
        values = {option.value for option in PROVIDER_BY_VALUE["openai"].models}
        assert model in values

    def test_azure_provider_has_no_static_model_picker(self) -> None:
        assert PROVIDER_BY_VALUE["azure-openai"].models == ()

    def test_openrouter_picker_uses_namespaced_ids(self) -> None:
        values = {option.value for option in PROVIDER_BY_VALUE["openrouter"].models}
        assert "openai/gpt-5.6-sol" in values

    def test_straitly_picker_uses_tier_defaults(self) -> None:
        option = PROVIDER_BY_VALUE["straitly"]
        values = {model.value for model in option.models}
        assert option.default_model == "claude-sonnet-5-5"
        assert "claude-sonnet-5-5" in values
        assert "deepseek/deepseek-v4-1-flash-1017" in values

    def test_martllm_picker_uses_tier_defaults(self) -> None:
        option = PROVIDER_BY_VALUE["martllm"]
        values = {model.value for model in option.models}
        assert option.default_model == "openai/gpt-6.1-sol"
        assert "openai/gpt-6.1-sol" in values
        assert "deepseek/deepseek-v4.1-flash-1214" in values

    def test_trustedrouter_picker_uses_namespaced_ids(self) -> None:
        # TrustedRouter rejects a bare model id ("gpt-5.4-mini"), so every
        # quick-pick — routing policy or pinned vendor model — must be
        # namespaced or onboarding writes a model the provider will refuse.
        values = {option.value for option in PROVIDER_BY_VALUE["trustedrouter"].models}
        assert values
        assert all("/" in value for value in values), values

    def test_codex_picker_lists_sol(self) -> None:
        values = {option.value for option in PROVIDER_BY_VALUE["codex"].models}
        assert "gpt-5.6-sol" in values

    def test_openai_default_model_is_unchanged(self) -> None:
        # #3931 explicitly does not re-point defaults; adding quick-picks
        # must not promote a GPT-5.6 tier to the default slot.
        assert PROVIDER_BY_VALUE["openai"].default_model == "gpt-5.4-mini"

    def test_openai_picker_selects_sol(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = PROVIDER_BY_VALUE["openai"]
        _wire_prompts(monkeypatch, select_values=["gpt-5.6-sol"])

        assert components.choose_model(provider, default="") == "gpt-5.6-sol"


class TestGpt61CatalogPresence:
    """The hosted default model stays selectable on the OpenAI-family pickers."""

    def test_pickers_list_gpt_6_1_sol(self) -> None:
        openai_values = {option.value for option in PROVIDER_BY_VALUE["openai"].models}
        codex_values = {option.value for option in PROVIDER_BY_VALUE["codex"].models}
        openrouter_values = {option.value for option in PROVIDER_BY_VALUE["openrouter"].models}
        assert "gpt-6.1-sol" in openai_values
        assert "gpt-6.1-sol" in codex_values
        assert "openai/gpt-6.1-sol" in openrouter_values


class TestClaudeNewModelsCatalogPresence:
    """Onboarding must keep the Anthropic default and accept a curated 5.x pick."""

    def test_anthropic_default_model_is_unchanged(self) -> None:
        assert PROVIDER_BY_VALUE["anthropic"].default_model == "claude-opus-4-7"

    def test_anthropic_picker_selects_sonnet_5_5(self, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = PROVIDER_BY_VALUE["anthropic"]
        _wire_prompts(monkeypatch, select_values=["claude-sonnet-5-5"])

        assert components.choose_model(provider, default="") == "claude-sonnet-5-5"
