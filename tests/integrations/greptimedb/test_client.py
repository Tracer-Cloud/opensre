"""GreptimeDB HTTP client: transport, auth, route fallback, and failure normalization.

Fixtures are recorded from a GreptimeDB 1.3.1 server (SQL and PromQL columnar
shapes, error bodies, 404 legacy routes) plus the documented 0.x Prometheus-style
shapes, so both wire formats are pinned.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

import httpx
import pytest

from integrations.greptimedb.client import (
    PROMQL_PATH,
    PROMQL_RANGE_PATH,
    SQL_PATH,
    GreptimeDBClient,
)
from integrations.greptimedb.config import GreptimeDBConfig
from integrations.probes import ProbeStatus

_ENDPOINT = "http://greptimedb.test:4000"

SQL_V1: dict[str, Any] = {
    "output": [
        {
            "records": {
                "schema": {
                    "column_schemas": [
                        {"name": "greptime_timestamp", "data_type": "TimestampMillisecond"},
                        {"name": "greptime_value", "data_type": "Float64"},
                        {"name": "instance", "data_type": "String"},
                    ]
                },
                "rows": [
                    [1795962459077, 24000.0, "127.0.0.1:4400"],
                    [1795962429077, 24000.0, "127.0.0.1:4400"],
                ],
                "total_rows": 2,
            }
        }
    ],
    "execution_time_ms": 18,
}

SQL_V0: dict[str, Any] = {
    "output": [
        {
            "records": [[1795962459077, 24000.0, "127.0.0.1:4400"]],
            "schema": {
                "column_schemas": [
                    {"name": "greptime_timestamp", "data_type": "TimestampMillisecond"},
                    {"name": "greptime_value", "data_type": "Float64"},
                    {"name": "instance", "data_type": "String"},
                ]
            },
        }
    ]
}

PROMQL_V1_RANGE: dict[str, Any] = {
    "output": [
        {
            "records": {
                "schema": {
                    "column_schemas": [
                        {"name": "app", "data_type": "String"},
                        {"name": "greptime_timestamp", "data_type": "TimestampMillisecond"},
                        {
                            "name": "count(greptime_cpu_limit_in_millicores.greptime_value)",
                            "data_type": "Int64",
                        },
                    ]
                },
                "rows": [
                    ["greptime-standalone", 1795962201000, 1],
                    ["greptime-standalone", 1795962261000, 1],
                ],
                "total_rows": 2,
            }
        }
    ],
    "execution_time_ms": 9,
}

PROMQL_V1_VECTOR: dict[str, Any] = {
    "output": [
        {
            "records": {
                "schema": {
                    "column_schemas": [
                        {"name": "greptime_value", "data_type": "Float64"},
                        {"name": "app", "data_type": "String"},
                        {"name": "greptime_timestamp", "data_type": "TimestampMillisecond"},
                    ]
                },
                "rows": [[24000.0, "greptime-standalone", 1795962501000]],
                "total_rows": 1,
            }
        }
    ]
}

PROMQL_V0_MATRIX: dict[str, Any] = {
    "status": "success",
    "data": {
        "resultType": "matrix",
        "result": [
            {
                "metric": {"__name__": "up", "job": "node"},
                "values": [[1700000000, "1"], [1700000060, "1"]],
            }
        ],
    },
}

Handler = Callable[[httpx.Request], httpx.Response]

# What a real server answers for the probe: one row, one column, the scalar 1.
SELECT_ONE: dict[str, Any] = {
    "output": [
        {
            "records": {
                "schema": {"column_schemas": [{"name": "1", "data_type": "Int32"}]},
                "rows": [[1]],
                "total_rows": 1,
            }
        }
    ]
}


def _client(handler: Handler, **config: Any) -> tuple[GreptimeDBClient, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    client = GreptimeDBClient(GreptimeDBConfig(endpoint=_ENDPOINT + "/", **config))
    client._client = httpx.Client(base_url=_ENDPOINT, transport=httpx.MockTransport(_record))
    return client, sent


def _json(status: HTTPStatus, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status, json=payload)


def _v1_server(**extra: Any) -> Handler:
    """A 1.x server: no legacy PromQL routes, SQL and PromQL in the columnar shape."""

    def _handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/health":
            return httpx.Response(HTTPStatus.OK, json={})
        if path == SQL_PATH:
            if request.content == b"sql=SELECT+1":
                return _json(HTTPStatus.OK, SELECT_ONE)
            return _json(HTTPStatus.OK, SQL_V1)
        if path == PROMQL_RANGE_PATH:
            return httpx.Response(HTTPStatus.NOT_FOUND)
        if path == PROMQL_PATH:
            if "start" not in request.url.params:
                return httpx.Response(
                    HTTPStatus.BAD_REQUEST,
                    text="Failed to deserialize query string: missing field `start`",
                )
            start, end = request.url.params.get("start"), request.url.params.get("end")
            return _json(HTTPStatus.OK, PROMQL_V1_RANGE if start != end else PROMQL_V1_VECTOR)
        return httpx.Response(HTTPStatus.NOT_FOUND)

    return _handle


def _v0_server() -> Handler:
    """A 0.x server: Prometheus-style PromQL routes, SQL rows beside their schema."""

    def _handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == SQL_PATH:
            if request.content == b"sql=SELECT+1":
                return _json(HTTPStatus.OK, SELECT_ONE)
            return _json(HTTPStatus.OK, SQL_V0)
        if path == PROMQL_RANGE_PATH:
            return _json(HTTPStatus.OK, PROMQL_V0_MATRIX)
        if path == PROMQL_PATH:
            return _json(
                HTTPStatus.OK,
                {
                    "status": "success",
                    "data": {
                        "resultType": "vector",
                        "result": [{"metric": {"__name__": "up"}, "value": [1700000000, "1"]}],
                    },
                },
            )
        return httpx.Response(HTTPStatus.NOT_FOUND)

    return _handle


@pytest.mark.parametrize("server", [_v1_server(), _v0_server()], ids=["v1", "v0"])
def test_sql_parses_either_wire_shape(server: Handler) -> None:
    client, sent = _client(server, database="prod", username="u", password="p")
    result = client.sql("SELECT * FROM metrics LIMIT 2")
    assert result["success"] is True
    assert [c["name"] for c in result["column_schemas"]] == [
        "greptime_timestamp",
        "greptime_value",
        "instance",
    ]
    assert result["records"][0] == {
        "greptime_timestamp": 1795962459077,
        "greptime_value": 24000.0,
        "instance": "127.0.0.1:4400",
    }
    assert result["row_count"] == len(result["rows"]) >= 1

    request = sent[0]
    assert request.method == "POST" and request.url.path == SQL_PATH
    assert request.url.params["db"] == "prod"
    assert request.content == b"sql=SELECT+%2A+FROM+metrics+LIMIT+2"
    expected = base64.b64encode(b"u:p").decode("ascii")
    assert request.headers["authorization"] == f"Basic {expected}"


def test_basic_auth_is_always_sent_and_db_is_optional_on_the_wire() -> None:
    # The only auth method is HTTP Basic; the database rides along as ?db= when set.
    client, sent = _client(_v1_server(), username="greptime", password="p w")
    assert client.sql("SELECT 1")["success"] is True
    assert "db" not in sent[0].url.params
    expected = base64.b64encode(b"greptime:p w").decode("ascii")
    assert sent[0].headers["authorization"] == f"Basic {expected}"
    with GreptimeDBClient(
        GreptimeDBConfig(endpoint=_ENDPOINT, username="greptime", password="pw")
    ) as bare:
        assert bare._headers() == {
            "Authorization": "Basic " + base64.b64encode(b"greptime:pw").decode("ascii")
        }


def test_sql_surfaces_the_servers_error_code_and_message() -> None:
    def _missing(_request: httpx.Request) -> httpx.Response:
        return _json(
            HTTPStatus.BAD_REQUEST,
            {
                "code": 4001,
                "error": "Failed to plan SQL: Table not found: greptime.public.missing_table",
                "execution_time_ms": 0,
            },
        )

    client, _ = _client(_missing)
    result = client.sql("SELECT * FROM missing_table")
    assert result == {
        "success": False,
        "error": "Failed to plan SQL: Table not found: greptime.public.missing_table",
        "status_code": HTTPStatus.BAD_REQUEST,
        "code": 4001,
    }


@pytest.mark.parametrize("status", [HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.INTERNAL_SERVER_ERROR])
def test_sql_non_json_failures_are_bounded(status: HTTPStatus) -> None:
    def _status(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="x" * 500)

    client, _ = _client(_status)
    result = client.sql("SELECT 1")
    assert result["success"] is False
    assert result["error"] == "x" * 200
    assert result["status_code"] == int(status)


def test_sql_transport_failure_is_returned_not_raised() -> None:
    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client, _ = _client(_down)
    failed = client.sql("SELECT 1")
    assert failed["success"] is False
    # Connectivity is proven by the first request, so that request names the check to run.
    assert failed["error"].startswith("GreptimeDB could not be reached (ConnectError)")
    assert "opensre integrations verify greptimedb" in failed["error"]


def test_sql_rejects_a_blank_statement_without_a_request() -> None:
    def _unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    client, sent = _client(_unexpected)
    assert client.sql("   ")["success"] is False
    assert sent == []


def test_promql_range_falls_back_to_the_v1_route_on_a_1_x_server() -> None:
    client, sent = _client(_v1_server(), database="public", username="greptime", password="pw")
    result = client.promql_range(
        "count(greptime_cpu_limit_in_millicores) by (app)", minutes=30, step_seconds=60
    )
    assert result["success"] is True and result["series_count"] == 1
    assert result["series"][0]["metric"]["app"] == "greptime-standalone"
    assert result["series"][0]["values"][0] == [1795962201.0, 1]

    legacy, current = sent
    assert legacy.url.path == PROMQL_RANGE_PATH and current.url.path == PROMQL_PATH
    params = current.url.params
    assert params["query"] == "count(greptime_cpu_limit_in_millicores) by (app)"
    assert params["step"] == "60s" and params["db"] == "public"
    assert abs(float(params["end"]) - float(params["start"]) - 30 * 60) < 1
    assert current.headers["authorization"].startswith("Basic ")
    assert (
        base64.b64decode(current.headers["authorization"].removeprefix("Basic ")) == b"greptime:pw"
    )


def test_promql_query_falls_back_when_the_instant_route_demands_start() -> None:
    client, sent = _client(_v1_server())
    result = client.promql_query("greptime_cpu_limit_in_millicores")
    assert result["success"] is True and result["series_count"] == 1
    assert result["series"][0]["values"] == [[1795962501.0, 24000.0]]
    assert [r.url.path for r in sent] == [PROMQL_PATH, PROMQL_PATH]
    first, second = sent
    assert "time" in first.url.params and "start" not in first.url.params
    assert second.url.params["start"] == second.url.params["end"]


def test_promql_uses_the_legacy_route_when_the_server_has_it() -> None:
    client, sent = _client(_v0_server())
    result = client.promql_range("up", minutes=10, step_seconds=60)
    assert result["success"] is True and result["series_count"] == 1
    assert result["series"][0]["metric"] == {"__name__": "up", "job": "node"}
    assert [r.url.path for r in sent] == [PROMQL_RANGE_PATH]
    assert sent[0].url.params["start"] and sent[0].url.params["step"] == "60s"

    client, sent = _client(_v0_server())
    assert client.promql_query("up")["series"][0]["values"] == [[1700000000, "1"]]
    assert [r.url.path for r in sent] == [PROMQL_PATH] and "time" in sent[0].url.params


def test_promql_genuine_bad_request_is_not_retried_on_the_other_route() -> None:
    def _legacy(request: httpx.Request) -> httpx.Response:
        if request.url.path == PROMQL_RANGE_PATH:
            return _json(
                HTTPStatus.BAD_REQUEST,
                {"status": "error", "errorType": "invalid", "error": "parse error"},
            )
        return _json(
            HTTPStatus.BAD_REQUEST, {"code": 2000, "error": "unexpected end of input inside braces"}
        )

    client, sent = _client(_legacy)
    result = client.promql_range("{", minutes=5, step_seconds=60)
    assert result["success"] is False
    assert result["error"] == "parse error" and result["error_type"] == "invalid"
    assert [r.url.path for r in sent] == [PROMQL_RANGE_PATH]


def test_promql_v1_bad_query_is_surfaced_with_its_code() -> None:
    def _handle(request: httpx.Request) -> httpx.Response:
        return _json(
            HTTPStatus.BAD_REQUEST,
            {
                "code": 2000,
                "error": "unexpected end of input inside braces",
                "execution_time_ms": 0,
            },
        )

    client, _ = _client(_handle)
    result = client.promql_query("{")
    assert result["success"] is False
    assert result["error"] == "unexpected end of input inside braces" and result["code"] == 2000


def test_promql_rejects_a_blank_query_without_a_request() -> None:
    def _unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    client, sent = _client(_unexpected)
    assert client.promql_query(" ")["success"] is False
    assert sent == []


@pytest.mark.parametrize(
    "body",
    [
        "html",  # a reverse-proxy landing page
        {"code": 4001, "error": "Failed to plan SQL: Table not found"},  # JSON error with HTTP 200
        {
            "output": [
                {
                    "records": {
                        "schema": {"column_schemas": [{"name": "x", "data_type": "Int32"}]},
                        "rows": [[2]],
                    }
                }
            ]
        },
        {"output": []},
    ],
)
def test_probe_rejects_a_200_that_is_not_a_select_one_result(body: Any) -> None:
    response = (
        httpx.Response(HTTPStatus.OK, text=body)
        if isinstance(body, str)
        else _json(HTTPStatus.OK, body)
    )

    def _landing(_request: httpx.Request) -> httpx.Response:
        return response

    client, _ = _client(_landing)
    probe = client.probe_access()
    assert probe.status is ProbeStatus.FAILED
    assert "answered HTTP 200 but" in probe.detail
    if isinstance(body, str):
        assert "not JSON" in probe.detail and "GREPTIMEDB_URL" in probe.detail
    elif body.get("error"):
        assert "returned an error" in probe.detail
    else:
        assert "instead of the scalar 1" in probe.detail


@pytest.mark.parametrize("value", [1, "1", 1.0])
def test_probe_passes_on_a_real_select_one_result(value: Any) -> None:
    def _ok(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(HTTPStatus.OK, json={})
        return _json(
            HTTPStatus.OK,
            {
                "output": [
                    {
                        "records": {
                            "schema": {"column_schemas": [{"name": "1", "data_type": "Int32"}]},
                            "rows": [[value]],
                            "total_rows": 1,
                        }
                    }
                ]
            },
        )

    client, _ = _client(_ok)
    assert client.probe_access().status is ProbeStatus.PASSED


def test_probe_passes_on_select_1() -> None:
    client, sent = _client(_v1_server(), database="prod")
    probe = client.probe_access()
    assert probe.status is ProbeStatus.PASSED
    assert "SELECT 1 ok, db=prod" in probe.detail
    assert [r.url.path for r in sent] == ["/v1/health", SQL_PATH]
    assert sent[1].content == b"sql=SELECT+1"


def test_probe_tolerates_a_missing_health_route() -> None:
    def _no_health(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(HTTPStatus.NOT_FOUND)
        return _json(HTTPStatus.OK, SELECT_ONE)

    client, _ = _client(_no_health)
    assert client.probe_access().status is ProbeStatus.PASSED


@pytest.mark.parametrize("status", [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN])
def test_probe_names_rejected_credentials(status: HTTPStatus) -> None:
    def _denied(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="denied")

    client, _ = _client(_denied, username="u", password="p")
    probe = client.probe_access()
    assert probe.status is ProbeStatus.FAILED
    assert (
        f"HTTP {int(status)}" in probe.detail
        and "GREPTIMEDB_USERNAME/GREPTIMEDB_PASSWORD" in probe.detail
    )


def test_probe_distinguishes_a_wrong_url_on_404() -> None:
    client, _ = _client(lambda _r: httpx.Response(HTTPStatus.NOT_FOUND, text="not found"))
    probe = client.probe_access()
    assert probe.status is ProbeStatus.FAILED
    assert "404" in probe.detail and "port 4000" in probe.detail


def test_probe_fails_fast_on_an_unhealthy_server() -> None:
    def _down(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(HTTPStatus.INTERNAL_SERVER_ERROR, text="starting")
        raise AssertionError("SQL probe must not run after a 5xx health check")

    client, sent = _client(_down)
    probe = client.probe_access()
    assert probe.status is ProbeStatus.FAILED and "HTTP 500: starting" in probe.detail
    assert [r.url.path for r in sent] == ["/v1/health"]


def test_probe_reports_transport_failure_without_dumping_details() -> None:
    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    client, _ = _client(_down)
    probe = client.probe_access()
    assert probe.status is ProbeStatus.FAILED
    assert probe.detail == f"Could not reach {_ENDPOINT} (ConnectTimeout)"


def test_client_closes_its_transport_on_exit() -> None:
    client, sent = _client(_v1_server())
    with client:
        client.sql("SELECT 1")
    assert len(sent) == 1 and client._client is None
    # Host, database, username and password are all needed before a client is usable.
    assert GreptimeDBClient(GreptimeDBConfig(endpoint=_ENDPOINT)).is_configured is False
    assert GreptimeDBClient(GreptimeDBConfig(username="u")).is_configured is False
    full = GreptimeDBConfig(endpoint=_ENDPOINT, database="public", username="u", password="p")
    assert GreptimeDBClient(full).is_configured


@pytest.mark.parametrize(
    "body",
    [
        {"message": "temporarily unavailable"},
        {"output": "nope"},
        {"output": [{"foo": "bar"}]},
        {"output": [{"records": {"rows": "not-a-list"}}]},
    ],
)
def test_sql_rejects_a_200_that_is_not_a_record_set(body: Any) -> None:
    def _proxy(_request: httpx.Request) -> httpx.Response:
        return _json(HTTPStatus.OK, body)

    client, _ = _client(_proxy)
    result = client.sql("SELECT 1")
    assert result["success"] is False, result
    assert "without a record set" in result["error"]
    assert result["status_code"] == HTTPStatus.OK


@pytest.mark.parametrize(
    "body",
    [
        {"output": []},
        {"output": [{"records": []}]},
        {
            "output": [
                {
                    "records": {
                        "schema": {"column_schemas": [{"name": "x", "data_type": "Int32"}]},
                        "rows": [],
                        "total_rows": 0,
                    }
                }
            ]
        },
        {"output": [{"affectedrows": 0}]},  # DDL/DML on 1.x: success with no rows
        {"output": [{"affectedrows": 3, "execution_time_ms": 1}]},
    ],
)
def test_sql_keeps_a_valid_empty_record_set_successful(body: Any) -> None:
    def _empty(_request: httpx.Request) -> httpx.Response:
        return _json(HTTPStatus.OK, body)

    client, _ = _client(_empty)
    result = client.sql("SELECT * FROM t WHERE 1 = 0")
    assert result["success"] is True and result["row_count"] == 0, result


def test_promql_range_accepts_an_absolute_window() -> None:
    captured: list[httpx.Request] = []

    def _capture(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json(HTTPStatus.OK, PROMQL_V0_MATRIX)

    client, _ = _client(_capture)
    start = datetime(2026, 12, 7, 14, 5, tzinfo=UTC)
    end = datetime(2026, 12, 7, 14, 20, tzinfo=UTC)
    result = client.promql_range("up", minutes=999, step_seconds=60, start=start, end=end)
    assert result["success"] is True
    params = captured[0].url.params
    # Fractional bounds survive to the wire (subsecond windows are not collapsed).
    assert float(params["start"]) == start.timestamp()
    assert float(params["end"]) == end.timestamp()


@pytest.mark.parametrize(
    "body",
    [
        {"output": [{"records": ["not a row"]}]},
        {"output": [{"records": [[1]], "schema": {"column_schemas": []}}]},
        {
            "output": [
                {
                    "records": {
                        "schema": {"column_schemas": [{"name": "a", "data_type": "Int32"}]},
                        "rows": [[1, 2]],
                        "total_rows": 1,
                    }
                }
            ]
        },
        {
            "output": [
                {
                    "records": {
                        "schema": {"column_schemas": [{"name": "a", "data_type": "Int32"}]},
                        "rows": ["x"],
                        "total_rows": 1,
                    }
                }
            ]
        },
    ],
)
def test_sql_rejects_rows_that_do_not_match_their_schema(body: Any) -> None:
    def _broken(_request: httpx.Request) -> httpx.Response:
        return _json(HTTPStatus.OK, body)

    client, _ = _client(_broken)
    result = client.sql("SELECT 1")
    assert result["success"] is False, result


@pytest.mark.parametrize(
    "body",
    [
        {"output": [{"foo": "bar"}]},
        {"output": [{"records": ["not a row"]}]},
        {
            "output": [
                {
                    "records": {
                        "schema": {
                            "column_schemas": [{"name": "t", "data_type": "TimestampMillisecond"}]
                        },
                        "rows": [[1, 2]],
                        "total_rows": 1,
                    }
                }
            ]
        },
    ],
)
def test_promql_rejects_a_200_that_is_not_a_record_set(body: Any) -> None:
    from integrations.greptimedb.client import PROMQL_RANGE_PATH

    def _proxy(_request: httpx.Request) -> httpx.Response:
        return _json(HTTPStatus.OK, body)

    client, _ = _client(_proxy)
    result = client.promql_range("up", minutes=5, step_seconds=60)
    assert result["success"] is False, result
    assert PROMQL_RANGE_PATH in ("", PROMQL_RANGE_PATH)  # sanity on the path constant


def test_promql_response_larger_than_the_byte_budget_is_refused_before_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import integrations.greptimedb.client as client_module

    monkeypatch.setattr(client_module, "GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES", 64)

    def _huge(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            HTTPStatus.OK, content=b"x" * 4096, headers={"content-type": "application/json"}
        )

    client, _ = _client(_huge)
    result = client.promql_range("up", minutes=5, step_seconds=60)
    assert result["success"] is False
    assert "exceeded" in result["error"] and "narrow the query" in result["error"]

    # Streaming changes nothing for ordinary responses: auth headers and params still go out.
    monkeypatch.setattr(client_module, "GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES", 32 * 1024 * 1024)
    captured: list[httpx.Request] = []

    def _ok(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json(HTTPStatus.OK, PROMQL_V0_MATRIX)

    client, _ = _client(_ok, database="public", username="greptime", password="pw")
    assert client.promql_range("up", minutes=5, step_seconds=60)["success"] is True
    assert captured[0].headers["authorization"].startswith("Basic ")
    assert captured[0].url.params["db"] == "public"
