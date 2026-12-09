"""The local-stack seed: SQL it emits, quoting, and idempotency (no Docker needed)."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

import httpx
import pytest

from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.local_stack import seed


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        sent.append(parse_qs(request.content.decode())["sql"][0])
        # DDL/DML answer with affectedrows on 1.x; the seed only checks success.
        return httpx.Response(HTTPStatus.OK, json={"output": [{"affectedrows": 1}]})

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_handle)
        ),
    )
    monkeypatch.setattr(seed, "wait_for_server", lambda *_a, **_k: None)
    return sent


def test_seed_creates_tables_clears_old_rows_then_inserts(statements: list[str]) -> None:
    written = seed.seed("http://127.0.0.1:4000")
    assert written == {"spans": 3, "logRecords": 6}
    assert statements[0].startswith("CREATE TABLE IF NOT EXISTS opentelemetry_traces")
    assert statements[1].startswith("CREATE TABLE IF NOT EXISTS opentelemetry_logs")
    assert statements[2].startswith("DELETE FROM opentelemetry_traces WHERE trace_id = ")
    assert statements[3].startswith("DELETE FROM opentelemetry_logs WHERE ")
    assert statements[4].startswith("INSERT INTO opentelemetry_traces VALUES ")
    assert statements[5].startswith("INSERT INTO opentelemetry_logs VALUES ")
    # The failing trace is seeded as root + two children, all errors, with a NULL parent for the root.
    assert statements[4].count("STATUS_CODE_ERROR") == 3
    assert "NULL, '0c8307abe7fedc703b7acc736d77dd3e'" in statements[4]
    # The error log lines carry the trace id; the normal traffic does not.
    assert statements[5].count("ERROR") == 3 and statements[5].count("'INFO'") == 3


def test_seed_sql_quotes_single_quotes_and_json(statements: list[str]) -> None:
    seed.seed("http://127.0.0.1:4000")
    insert = next(s for s in statements if s.startswith("INSERT INTO opentelemetry_logs"))
    assert "{'service.name'" not in insert  # JSON is a quoted string literal, not a bare dict
    assert '\'{"service.name": "frontend", "service.namespace": "opentelemetry-demo"}\'' in insert
    row = seed._log_row(
        now_nano=1,
        service="svc",
        severity_number=17,
        severity_text="ERROR",
        body="it's broken",
        trace_id=None,
        span_id=None,
    )
    assert "'it''s broken'" in row  # embedded quote doubled


def test_seed_reports_failures_with_the_statement(
    statements: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            HTTPStatus.BAD_REQUEST, json={"code": 4001, "error": "Failed to plan SQL: nope"}
        )

    monkeypatch.setattr(
        GreptimeDBClient,
        "_get_client",
        lambda self: httpx.Client(
            base_url=self.config.endpoint, transport=httpx.MockTransport(_fail)
        ),
    )
    with pytest.raises(SystemExit, match="nope"):
        seed.seed("http://127.0.0.1:4000")


def test_payload_helpers_default_to_the_vendor_tables() -> None:
    traces = seed.traces_insert(1)
    logs = seed.logs_insert(1)
    assert traces.startswith("INSERT INTO opentelemetry_traces VALUES (")
    assert logs.startswith("INSERT INTO opentelemetry_logs VALUES (")
    assert seed.traces_insert(1, table="custom_spans").startswith(
        "INSERT INTO custom_spans VALUES ("
    )
    constants: dict[str, Any] = {"trace": seed.ERROR_TRACE_ID, "root": seed.ROOT_SPAN_ID}
    assert len(constants["trace"]) == 32 and len(constants["root"]) == 16
