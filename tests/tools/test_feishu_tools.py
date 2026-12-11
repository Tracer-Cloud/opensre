from __future__ import annotations

import importlib
import inspect
import json

import pytest

from core.domain.types.tools import ToolSurface
from integrations.feishu.credentials import FeishuCredentials
from integrations.feishu.tools.feishu_list_messages_tool import (
    FeishuListMessagesTool,
    feishu_list_messages,
)
from integrations.feishu.tools.feishu_send_message_tool import (
    FeishuSendMessageTool,
    feishu_send_message,
)
from tools.registry import clear_tool_registry_cache, get_registered_tool_map


def test_feishu_tools_are_discovered_on_expected_surfaces() -> None:
    clear_tool_registry_cache()
    tool_map = get_registered_tool_map()
    assert "feishu_send_message" in tool_map
    assert "feishu_list_messages" in tool_map
    assert tool_map["feishu_send_message"].surfaces == (ToolSurface.ACTION,)
    assert set(tool_map["feishu_list_messages"].surfaces) == {
        ToolSurface.CHAT,
        ToolSurface.ACTION,
    }
    assert tool_map["feishu_list_messages"].concurrency_safe is True


def test_extract_params_returns_no_credentials() -> None:
    sources = {
        "feishu": {
            "domain": "open.feishu.cn",
            "app_id": "cli_123",
            "app_secret": "sec_123",
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/secret",
            "webhook_secret": "hook_sec",
            "default_chat_id": "oc_default",
        }
    }
    assert feishu_send_message.extract_params(sources) == {}
    assert feishu_list_messages.extract_params(sources) == {}


def test_list_messages_init_is_only_registry_entrypoint() -> None:
    pkg = importlib.import_module("integrations.feishu.tools.feishu_list_messages_tool")
    source = inspect.getsource(pkg)
    assert "class FeishuListMessagesTool" not in source
    assert "TOOL_MODULES" in source


def test_feishu_send_message_uses_resolved_credentials_app_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_send_message_tool.delivery.load_credentials_from_env",
        lambda chat_id_override=None: FeishuCredentials(
            domain="open.feishu.cn",
            app_id="cli_123",
            app_secret="sec_123",
            chat_id=chat_id_override or "oc_default",
        ),
    )
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_send_message_tool.delivery.post_feishu_message",
        lambda *_a, **_kw: (True, "", "om_999"),
    )

    tool = FeishuSendMessageTool()
    assert tool.is_available({"feishu": {"app_id": "cli_123", "app_secret": "sec_123"}}) is True
    assert (
        tool.is_available({"feishu": {"config": {"app_id": "cli_123", "app_secret": "sec_123"}}})
        is True
    )
    res = tool.run(message="Service healthy")
    assert res["status"] == "sent"
    assert res["sent"] is True
    assert res["chat_id"] == "oc_default"
    assert res["message_id"] == "om_999"
    assert "error" not in res


def test_feishu_send_message_webhook_rejects_explicit_chat_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://open.feishu.cn/open-apis/bot/v2/hook/abc")
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    monkeypatch.setattr("integrations.catalog.resolve_effective_integrations", lambda: {})

    tool = FeishuSendMessageTool()
    res = tool.run(message="Hello", chat_id="oc_explicit")
    assert res["status"] == "failed"
    assert res["error_type"] == "configuration_error"


def test_feishu_list_messages_reads_live_payload_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_list_messages_tool.reader.load_credentials_from_env",
        lambda chat_id_override=None, **_kwargs: FeishuCredentials(
            domain="open.feishu.cn",
            app_id="cli_123",
            app_secret="sec_123",
            chat_id=chat_id_override or "oc_incident",
        ),
    )
    post_content = json.dumps(
        {
            "title": "Alert",
            "content": [
                [
                    {"tag": "text", "text": "CPU 95% "},
                    {"tag": "at", "user_name": "@oncall"},
                    {"tag": "text", "text": " see "},
                    {"tag": "a", "text": "Runbook", "href": "https://docs.example.com/runbook"},
                ],
                [{"tag": "a", "href": "https://status.example.com"}],
            ],
        }
    )
    card_content = json.dumps(
        {
            "header": {"title": {"tag": "plain_text", "content": "Deploy"}},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "v1.2 rolled out"}}],
        }
    )
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_list_messages_tool.reader.list_feishu_messages",
        lambda *_a, **_kw: (
            True,
            "",
            [
                {
                    "message_id": "om_1",
                    "create_time": "1700000000000",
                    "msg_type": "text",
                    "sender": {"id": "ou_1"},
                    "body": {"content": '{"text": "DB latency spiking"}'},
                },
                {
                    "message_id": "om_2",
                    "create_time": "1700000001000",
                    "msg_type": "post",
                    "body": {"content": post_content},
                },
                {
                    "message_id": "om_3",
                    "create_time": "1700000002000",
                    "msg_type": "interactive",
                    "body": {"content": card_content},
                },
            ],
        ),
    )

    tool = FeishuListMessagesTool()
    assert tool.is_available({"feishu": {"webhook_url": "https://open.feishu.cn/hook/x"}}) is False
    assert tool.is_available({"feishu": {"app_id": "cli_123", "app_secret": "sec_123"}}) is True

    res = tool.run(limit=3)
    assert res["status"] == "ok"
    assert res["chat_id"] == "oc_incident"
    assert res["message_count"] == 3
    assert res["truncated"] is True
    assert "error" not in res
    assert res["messages"][0]["sender_id"] == "ou_1"
    assert res["messages"][0]["text"] == "DB latency spiking"
    assert res["messages"][1]["text"] == (
        "Alert\nCPU 95% @oncall see [Runbook](https://docs.example.com/runbook)\n"
        "https://status.example.com"
    )
    assert res["messages"][2]["text"] == "Deploy\nv1.2 rolled out"


def test_feishu_list_messages_rejects_invalid_container_type() -> None:
    tool = FeishuListMessagesTool()
    res = tool.run(container_id_type="channel")
    assert res["status"] == "failed"
    assert res["error_type"] == "validation_error"
