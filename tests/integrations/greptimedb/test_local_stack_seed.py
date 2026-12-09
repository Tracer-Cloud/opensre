"""Seed errors must fail even when GreptimeDB returns HTTP 200."""

from http import HTTPStatus

import httpx
import pytest

from tests.e2e.greptimedb.seed import _write_rows


def test_seed_rejects_sql_errors_in_successful_http_response() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(HTTPStatus.OK, json={"code": 4001, "error": "table already exists"})

    with (
        httpx.Client(
            base_url="http://127.0.0.1:4000", transport=httpx.MockTransport(handle)
        ) as client,
        pytest.raises(SystemExit, match="table already exists"),
    ):
        _write_rows(client, now_nano=1)
