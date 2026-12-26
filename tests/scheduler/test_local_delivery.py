"""Unit tests for local interactive-shell loop inbox reading."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from infrastructure.scheduling.scheduler.local_delivery import get_loop_messages


def _record(message_id: str, message: str) -> str:
    return json.dumps(
        {
            "message_id": message_id,
            "task_id": "task-1",
            "loop_id": "loop-1",
            "name": "Check loop",
            "created_at": "2026-12-25T00:00:00+00:00",
            "message": message,
            "prompt": "prompt",
        }
    )


@pytest.mark.parametrize("non_object", ["null", "[]", "42", '"hello"', "true"])
def test_get_loop_messages_skips_non_object_jsonl_entries(
    tmp_path: Path, non_object: str
) -> None:
    inbox = tmp_path / "scheduler_loop_messages.jsonl"
    inbox.write_text(
        "\n".join(
            [
                _record("m1", "older ok"),
                "",
                "{not-json",
                non_object,
                _record("m2", "newer ok"),
                non_object,
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    messages = get_loop_messages(limit=2, inbox_path=inbox)
    assert [(m.message_id, m.message) for m in messages] == [
        ("m2", "newer ok"),
        ("m1", "older ok"),
    ]


def test_get_loop_messages_respects_limit_after_skipping_invalid_entries(
    tmp_path: Path,
) -> None:
    inbox = tmp_path / "scheduler_loop_messages.jsonl"
    inbox.write_text(
        "\n".join([_record("m1", "first"), "null", _record("m2", "second"), "[]"]) + "\n",
        encoding="utf-8",
    )

    messages = get_loop_messages(limit=1, inbox_path=inbox)
    assert [m.message_id for m in messages] == ["m2"]
