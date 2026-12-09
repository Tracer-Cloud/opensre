"""Seed a local GreptimeDB with OTLP-shaped logs and traces for the e2e suite.

GreptimeDB's OTLP ingestion writes ``opentelemetry_logs`` and
``opentelemetry_traces`` tables whose columns our tools resolve (``service.name``
inside ``resource_attributes``, ``parent_span_id`` null for roots,
``span_status_code`` enums, TAG/TIMESTAMP/FIELD semantics). This seed creates
those two tables with the same schema and inserts rows through SQL, so it works
on every build — stock containers ship without the default OTLP pipelines that
hosted deployments provision, and nothing in OpenSRE depends on how the data
arrived. The content is deterministic: one failing checkout trace whose root and
two children are errors, error log records carrying that trace id, and normal
traffic from other services. Constants are importable so tests query by the
same ids.

    make greptimedb-local-seed                                  # http://127.0.0.1:4000
    python -m integrations.greptimedb.local_stack.seed --url http://127.0.0.1:4100

No auth is configured on the local stack; the placeholder credentials below are
ignored by a server with auth disabled.
"""

from __future__ import annotations

import argparse
import sys
import time
from http import HTTPStatus
from typing import Any

import httpx

from integrations.greptimedb.client import GreptimeDBClient
from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_LOGS_TABLE,
    DEFAULT_GREPTIMEDB_TRACES_TABLE,
    GreptimeDBConfig,
)

DEFAULT_URL = "http://127.0.0.1:4000"
DEFAULT_PORT_ENV = "GREPTIMEDB_LOCAL_PORT"
READY_TIMEOUT_SECONDS = 60
PLACEHOLDER_USERNAME = "greptime"
PLACEHOLDER_PASSWORD = "greptime"

SERVICE = "checkout"
PIPELINE = "opensre-e2e-seed"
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


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _json(payload: dict[str, Any]) -> str:
    import json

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
        f"'SPAN_KIND_SERVER', {_q(name)}, {_q(status)}, {_q(message)}, '', 'opensre-seed', '', {_q(service)}, "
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
        f"{_json({'code.filepath': 'services/checkout.js'})}, 1, 'opensre-seed', '', NULL, NULL, {_resource(service)}, NULL)"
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
                body=f"request completed ({PIPELINE})",
                trace_id=None,
                span_id=None,
            )
        )
    return f"INSERT INTO {table} VALUES {', '.join(rows)}"


def wait_for_server(url: str, *, timeout_seconds: int = READY_TIMEOUT_SECONDS) -> None:
    """Block until ``GET /v1/health`` answers 200, or exit with a clear message."""
    deadline = time.time() + timeout_seconds
    last_error = ""
    while time.time() < deadline:
        try:
            if httpx.get(f"{url}/v1/health", timeout=2).status_code == HTTPStatus.OK:
                return
        except httpx.HTTPError as exc:
            last_error = type(exc).__name__
        time.sleep(1)
    sys.exit(f"GreptimeDB did not become ready at {url} within {timeout_seconds}s ({last_error})")


def seed(url: str) -> dict[str, int]:
    """Create the OTLP-shaped tables and insert the seed rows; return the counts written."""
    wait_for_server(url)
    config = GreptimeDBConfig(
        endpoint=url,
        database="public",
        username=PLACEHOLDER_USERNAME,
        password=PLACEHOLDER_PASSWORD,
        timeout_seconds=30,
    )
    now_nano = time.time_ns() - 10_000_000_000  # ten seconds ago: inside any default window
    with GreptimeDBClient(config) as client:
        statements = [
            _TRACES_DDL.format(traces=DEFAULT_GREPTIMEDB_TRACES_TABLE),
            _LOGS_DDL.format(logs=DEFAULT_GREPTIMEDB_LOGS_TABLE),
            f"DELETE FROM {DEFAULT_GREPTIMEDB_TRACES_TABLE} WHERE trace_id = {_q(ERROR_TRACE_ID)}",
            f"DELETE FROM {DEFAULT_GREPTIMEDB_LOGS_TABLE} WHERE body LIKE {_q(f'%{PIPELINE}%')} OR trace_id = {_q(ERROR_TRACE_ID)} OR body = {_q('API request failed')}",
            traces_insert(now_nano),
            logs_insert(now_nano),
        ]
        for statement in statements:
            result = client.sql(statement)
            if not result["success"]:
                sys.exit(f"Seed failed at {statement[:60]!r}: {result['error']}")
    return {"spans": 3, "logRecords": 3 + len(INFO_SERVICES)}


def main(argv: list[str] | None = None) -> int:
    import os

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--url",
        default=f"http://127.0.0.1:{os.getenv(DEFAULT_PORT_ENV, '4000')}",
        help="GreptimeDB HTTP endpoint of the local stack",
    )
    args = parser.parse_args(argv)
    url = args.url.rstrip("/")
    written = seed(url)
    print(f"Seeded {url}: {written['spans']} spans, {written['logRecords']} log records")
    print(f"Failing trace id: {ERROR_TRACE_ID} (services: frontend, {SERVICE}, payment)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
