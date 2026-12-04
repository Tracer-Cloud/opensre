from __future__ import annotations

import pytest

from integrations.feishu.tools.feishu_list_messages_tool import FeishuListMessagesTool
from integrations.feishu.tools.feishu_send_message_tool import FeishuSendMessageTool


def test_feishu_send_message_app_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_send_message_tool.delivery._resolved_config",
        lambda: {
            "domain": "open.feishu.cn",
            "app_id": "cli_123",
            "app_secret": "sec_123",
            "default_chat_id": "oc_default",
        },
    )
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_send_message_tool.delivery.post_feishu_message",
        lambda *_a, **_kw: (True, "", "om_999"),
    )

    tool = FeishuSendMessageTool()
    assert tool.is_available({"feishu": {"app_id": "cli_123", "app_secret": "sec_123"}}) is True
    res = tool.run(message="Service healthy")
    assert res["status"] == "sent"
    assert res["sent"] is True
    assert res["chat_id"] == "oc_default"
    assert res["message_id"] == "om_999"


def test_feishu_send_message_webhook_rejects_explicit_chat_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_send_message_tool.delivery._resolved_config",
        lambda: {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc"},
    )
    tool = FeishuSendMessageTool()
    res = tool.run(message="Hello", chat_id="oc_explicit")
    assert res["status"] == "failed"
    assert res["error_type"] == "configuration_error"


def test_feishu_list_messages_reads_chat_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_list_messages_tool.tool._resolved_config",
        lambda: {
            "domain": "open.feishu.cn",
            "app_id": "cli_123",
            "app_secret": "sec_123",
            "default_chat_id": "oc_incident",
        },
    )
    monkeypatch.setattr(
        "integrations.feishu.tools.feishu_list_messages_tool.tool.list_feishu_messages",
        lambda *_a, **_kw: (
            True,
            "",
            [
                {
                    "message_id": "om_1",
                    "create_time": "1700000000000",
                    "msg_type": "text",
                    "body": {"content": '{"text": "DB latency spiking"}'},
                }
            ],
        ),
    )

    tool = FeishuListMessagesTool()
    res = tool.run()
    assert res["status"] == "ok"
    assert res["chat_id"] == "oc_incident"
    assert len(res["messages"]) == 1
    assert res["messages"][0]["text"] == "DB latency spiking"
