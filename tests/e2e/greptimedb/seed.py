"""Seed OTLP-shaped logs, traces and a PromQL metric on a disposable local stack.

This writes through SQL so the tests can exercise reads without provisioning OTLP
ingestion pipelines. It does not test OTLP ingestion.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from http import HTTPStatus
from typing import Any

import httpx

from config.constants import DEFAULT_GREPTIMEDB_LOGS_TABLE, DEFAULT_GREPTIMEDB_TRACES_TABLE

READY_TIMEOUT_SECONDS = 60
PLACEHOLDER_USERNAME = "greptime"
PLACEHOLDER_PASSWORD = "greptime"

SERVICE = "checkout"
SEED_SCOPE = "opensre-seed"
METRIC_NAME = "opensre_e2e_checkout_errors_total"
METRIC_VALUE = 3
#: A failing trace: root ``POST /checkout`` (frontend) → ``PlaceOrder`` (checkout)
#: → ``Charge`` (payment); all three spans carry ERROR.
ERROR_TRACE_ID = "0c8307abe7fedc703b7acc736d77dd3e"
ROOT_SPAN_ID = "a1b2c3d4e5f60718"
CHECKOUT_SPAN_ID = "b2c3d4e5f6071829"
PAYMENT_SPAN_ID = "c3d4e5f60718293a"
ERROR_MESSAGE = "Payment request failed. Invalid token."
#: Normal traffic so unfiltered queries have something to show.
INFO_SERVICES = ("frontend", "cart", "product-catalog")

_TRACES_DDL = """
CREATE TABLE IF NOT EXISTS {traces} (
    "timestamp" TIMESTAMP(9) TIME INDEX,
    timestamp_end TIMESTAMP(9),
    duration_nano INT64,
    parent_span_id STRING,
    trace_id STRING,
    span_id STRING,
    span_kind STRING,
    span_name STRING,
    span_status_code STRING,
    span_status_message STRING,
    trace_state STRING,
    scope_name STRING,
    scope_version STRING,
    service_name STRING,
    span_attributes JSON,
    scope_attributes JSON,
    resource_attributes JSON,
    span_events JSON,
    span_links JSON,
    PRIMARY KEY (service_name, trace_id, span_id)
)
"""

_LOGS_DDL = """
CREATE TABLE IF NOT EXISTS {logs} (
    "timestamp" TIMESTAMP(9) TIME INDEX,
    trace_id STRING,
    span_id STRING,
    severity_text STRING,
    severity_number INT32,
    body STRING,
    log_attributes JSON,
    trace_flags INT32,
    scope_name STRING,
    scope_version STRING,
    scope_attributes JSON,
    scope_schema_url STRING,
    resource_attributes JSON,
    resource_schema_url STRING,
    PRIMARY KEY (scope_name, trace_id, span_id)
)
"""

_METRIC_DDL = f"""
CREATE TABLE IF NOT EXISTS {METRIC_NAME} (
    greptime_timestamp TIMESTAMP(3) TIME INDEX,
    greptime_value DOUBLE,
    "service" STRING PRIMARY KEY
)
"""


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _json(payload: dict[str, Any]) -> str:
    return _q(json.dumps(payload, ensure_ascii=False))


def _resource(service: str) -> str:
    return _json({"service.name": service, "service.namespace": "opentelemetry-demo"})


def _span_row(
    *,
    now_nano: int,
    service: str,
    span_id: str,
    parent_span_id: str | None,
    name: str,
    offset_nano: int,
    duration_nano: int,
    error: bool,
) -> str:
    start = now_nano + offset_nano
    status = "STATUS_CODE_ERROR" if error else "STATUS_CODE_OK"
    message = ERROR_MESSAGE if error else ""
    parent = "NULL" if parent_span_id is None else _q(parent_span_id)
    attributes = {"http.method": "POST", "http.response.status_code": 500 if error else 200}
    return (
        f"({start}, {start + duration_nano}, {duration_nano}, {parent}, {_q(ERROR_TRACE_ID)}, {_q(span_id)}, "
        f"'SPAN_KIND_SERVER', {_q(name)}, {_q(status)}, {_q(message)}, '', {_q(SEED_SCOPE)}, '', {_q(service)}, "
        f"{_json(attributes)}, NULL, {_resource(service)}, NULL, NULL)"
    )


def _log_row(
    *,
    now_nano: int,
    service: str,
    severity_number: int,
    severity_text: str,
    body: str,
    trace_id: str | None,
    span_id: str | None,
) -> str:
    trace = "NULL" if trace_id is None else _q(trace_id)
    span = "NULL" if span_id is None else _q(span_id)
    return (
        f"({now_nano}, {trace}, {span}, {_q(severity_text)}, {severity_number}, {_q(body)}, "
        f"{_json({'code.filepath': 'services/checkout.js'})}, 1, {_q(SEED_SCOPE)}, '', NULL, NULL, {_resource(service)}, NULL)"
    )


def traces_insert(now_nano: int, table: str = DEFAULT_GREPTIMEDB_TRACES_TABLE) -> str:
    rows = [
        _span_row(
            now_nano=now_nano,
            service="frontend",
            span_id=ROOT_SPAN_ID,
            parent_span_id=None,
            name="POST /checkout",
            offset_nano=0,
            duration_nano=230_000_000,
            error=True,
        ),
        _span_row(
            now_nano=now_nano,
            service=SERVICE,
            span_id=CHECKOUT_SPAN_ID,
            parent_span_id=ROOT_SPAN_ID,
            name="oteldemo.CheckoutService/PlaceOrder",
            offset_nano=5_000_000,
            duration_nano=215_000_000,
            error=True,
        ),
        _span_row(
            now_nano=now_nano,
            service="payment",
            span_id=PAYMENT_SPAN_ID,
            parent_span_id=CHECKOUT_SPAN_ID,
            name="oteldemo.PaymentService/Charge",
            offset_nano=20_000_000,
            duration_nano=190_000_000,
            error=True,
        ),
    ]
    return f"INSERT INTO {table} VALUES {', '.join(rows)}"


def logs_insert(now_nano: int, table: str = DEFAULT_GREPTIMEDB_LOGS_TABLE) -> str:
    rows = [
        _log_row(
            now_nano=now_nano + 210_000_000,
            service="payment",
            severity_number=17,
            severity_text="ERROR",
            body=ERROR_MESSAGE,
            trace_id=ERROR_TRACE_ID,
            span_id=PAYMENT_SPAN_ID,
        ),
        _log_row(
            now_nano=now_nano + 220_000_000,
            service=SERVICE,
            severity_number=17,
            severity_text="ERROR",
            body="PlaceOrder failed: payment charge returned an error",
            trace_id=ERROR_TRACE_ID,
            span_id=CHECKOUT_SPAN_ID,
        ),
        _log_row(
            now_nano=now_nano + 230_000_000,
            service="frontend",
            severity_number=17,
            severity_text="ERROR",
            body="API request failed",
            trace_id=ERROR_TRACE_ID,
            span_id=ROOT_SPAN_ID,
        ),
    ]
    for index, service in enumerate(INFO_SERVICES):
        rows.append(
            _log_row(
                now_nano=now_nano + index * 1_000_000,
                service=service,
                severity_number=9,
                severity_text="INFO",
                body="request completed",
                trace_id=None,
                span_id=None,
            )
        )
    return f"INSERT INTO {table} VALUES {', '.join(rows)}"


def _wait_for_server(client: httpx.Client) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            if client.get("/v1/health", timeout=2).status_code == HTTPStatus.OK:
                return
        except httpx.TransportError:
            pass
        time.sleep(1)
    sys.exit(f"GreptimeDB at {client.base_url} was not ready after {READY_TIMEOUT_SECONDS}s")


def _write_rows(client: httpx.Client, now_nano: int) -> None:
    statements = (
        _TRACES_DDL.format(traces=DEFAULT_GREPTIMEDB_TRACES_TABLE),
        _LOGS_DDL.format(logs=DEFAULT_GREPTIMEDB_LOGS_TABLE),
        _METRIC_DDL,
        f"DELETE FROM {DEFAULT_GREPTIMEDB_TRACES_TABLE} WHERE trace_id = {_q(ERROR_TRACE_ID)}",
        f"DELETE FROM {DEFAULT_GREPTIMEDB_LOGS_TABLE} WHERE scope_name = {_q(SEED_SCOPE)}",
        traces_insert(now_nano),
        logs_insert(now_nano),
        f"INSERT INTO {METRIC_NAME} VALUES ({now_nano // 1_000_000}, {METRIC_VALUE}, {_q(SERVICE)})",
    )
    for statement in statements:
        response = client.post("/v1/sql", data={"db": "public", "sql": statement})
        if not response.is_success or not response.json().get("output"):
            sys.exit(f"Seed failed at {statement.strip()[:60]!r}: {response.text}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed a disposable local GreptimeDB stack.")
    parser.add_argument("--port", type=int, required=True, help="Published loopback HTTP port")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    url = f"http://127.0.0.1:{args.port}"
    with httpx.Client(base_url=url, timeout=10, trust_env=False) as client:
        _wait_for_server(client)
        _write_rows(client, time.time_ns() - 10_000_000_000)
    print(f"Seeded logs, metrics and traces at {url} (trace {ERROR_TRACE_ID})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
