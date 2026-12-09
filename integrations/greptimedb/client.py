"""GreptimeDB HTTP API client.

The only module that talks to GreptimeDB: SQL over ``POST /v1/sql`` and PromQL
over ``GET /v1/promql…``. Parsing lives in :mod:`integrations.greptimedb.normalization`;
this module owns URLs, auth, and turning HTTP outcomes into plain dicts.
Every method is read-only; transport and HTTP failures come back as
``{"success": False, "error": ...}`` rather than raising, so a tool can hand them
to the agent unchanged.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any

import httpx

from config.constants.greptimedb import (
    DEFAULT_GREPTIMEDB_PROMQL_STEP_SECONDS as DEFAULT_PROMQL_STEP_SECONDS,
)
from config.constants.greptimedb import (
    GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES,
)
from integrations.greptimedb.config import GreptimeDBConfig
from integrations.greptimedb.normalization import (
    column_schemas_from_sql_payload,
    error_message,
    has_record_set,
    parse_promql_payload,
    rows_as_records,
    rows_from_sql_payload,
)
from integrations.probes import ProbeResult

SQL_PATH = "/v1/sql"
PROMQL_PATH = "/v1/promql"
#: 0.x serves the Prometheus-style routes; 1.x serves only ``/v1/promql`` with
#: ``start``/``end``/``step`` and answers in the SQL columnar shape. The client
#: tries the legacy route first and falls back when it is missing, so one tool
#: works against either release.
PROMQL_RANGE_PATH = "/v1/promql/range"
HEALTH_PATH = "/v1/health"
PROBE_SQL = "SELECT 1"

_AUTH_REJECTED_HINT = (
    "Check GREPTIMEDB_USERNAME/GREPTIMEDB_PASSWORD against the database's credentials."
)


def time_bounds(minutes: int) -> tuple[datetime, datetime]:
    """``(start, now)`` for a look-back window of at least one minute."""
    now = datetime.now(UTC)
    return now - timedelta(minutes=max(int(minutes), 1)), now


def _transport_error(kind: str) -> str:
    """A connection-level failure, naming the command that tells the operator what is wrong.

    Tools are offered as soon as credentials classify; connectivity is proven by
    ``opensre integrations verify greptimedb`` or by the first request, so that
    request must say what to run when it cannot reach the server.
    """
    return (
        f"GreptimeDB could not be reached ({kind}). Run `opensre integrations verify greptimedb` "
        "to check the host, credentials and network."
    )


def failure(response: httpx.Response) -> dict[str, Any]:
    """Normalized failure for a non-2xx GreptimeDB response.

    GreptimeDB error bodies carry ``{"code", "error"}``; the Prometheus-style
    routes carry ``{"status": "error", "error", "errorType"}``. Both surface as
    ``error``, with the numeric ``code`` when there is one.
    """
    result: dict[str, Any] = {
        "success": False,
        "error": error_message(response.text) or f"HTTP {response.status_code}",
        "status_code": response.status_code,
    }
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        if "code" in body:
            result["code"] = body["code"]
        if "errorType" in body:
            result["error_type"] = body["errorType"]
    return result


def select_one_problem(response: httpx.Response) -> str | None:
    """Why a 200 response is not a valid ``SELECT 1`` result, or ``None`` when it is.

    A reverse proxy serving an HTML landing page, or a JSON error delivered with
    200, must not pass as a verified GreptimeDB connection.
    """
    try:
        payload = response.json()
    except ValueError:
        snippet = response.text.strip().replace("\n", " ")[:80]
        return f"the body is not JSON ({snippet!r}); is GREPTIMEDB_URL the HTTP API endpoint?"
    if isinstance(payload, dict) and payload.get("error"):
        return f"returned an error: {error_message(response.text)}"
    rows = rows_from_sql_payload(payload)
    if len(rows) != 1 or len(rows[0]) != 1 or rows[0][0] not in (1, "1", 1.0):
        return f"returned {rows!r} instead of the scalar 1"
    return None


class GreptimeDBClient:
    """Read-only client over the GreptimeDB HTTP API, scoped to one configured database."""

    def __init__(self, config: GreptimeDBConfig) -> None:
        self.config = config
        self._client: httpx.Client | None = None

    @property
    def is_configured(self) -> bool:
        return self.config.is_configured

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self.config.timeout_seconds)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> GreptimeDBClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _base_url(self) -> str:
        return self.config.endpoint.rstrip("/")

    def _headers(self) -> dict[str, str]:
        """HTTP Basic auth from the configured username/password — the only auth method."""
        raw = f"{self.config.username}:{self.config.password}".encode()
        return {"Authorization": f"Basic {base64.b64encode(raw).decode('ascii')}"}

    def _params(self) -> dict[str, str]:
        return {"db": self.config.database} if self.config.database else {}

    def probe_access(self) -> ProbeResult:
        """Prove the endpoint is reachable and the credentials authenticate.

        ``GET /v1/health`` only proves transport, so the verdict comes from
        ``SELECT 1`` through ``/v1/sql`` with the configured auth and ``db``:
        that is exactly what every tool does afterwards. A 404 is called out
        separately because it means the URL is wrong, not the credentials.
        """
        endpoint = self._base_url()
        sql_url = f"{endpoint}{SQL_PATH}"
        try:
            client = self._get_client()
            health = client.get(f"{endpoint}{HEALTH_PATH}", headers=self._headers())
            # Older builds may not expose /v1/health; the SQL probe decides anyway.
            if health.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
                return ProbeResult.failed(
                    "GreptimeDB health check failed: "
                    f"HTTP {health.status_code}: {failure(health)['error']}"
                )
            response = client.post(
                sql_url,
                headers=self._headers(),
                params=self._params(),
                data={"sql": PROBE_SQL},
            )
        except httpx.HTTPError as exc:
            return ProbeResult.failed(f"Could not reach {endpoint} ({type(exc).__name__})")
        except Exception as exc:
            return ProbeResult.failed(f"{type(exc).__name__}: {exc}")

        status = response.status_code
        if status == HTTPStatus.OK:
            problem = select_one_problem(response)
            if problem is not None:
                return ProbeResult.failed(f"{endpoint} answered HTTP 200 but {problem}")
            db = f", db={self.config.database}" if self.config.database else ""
            return ProbeResult.passed(f"Connected to GreptimeDB at {endpoint} (SELECT 1 ok{db}).")
        if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            return ProbeResult.failed(
                f"GreptimeDB rejected the username/password (HTTP {status}). {_AUTH_REJECTED_HINT}"
            )
        if status == HTTPStatus.NOT_FOUND:
            return ProbeResult.failed(
                f"HTTP 404 from {sql_url} — check GREPTIMEDB_URL is the HTTP endpoint "
                "(default port 4000)."
            )
        return ProbeResult.failed(f"{failure(response)['error']} (HTTP {status}, {sql_url})")

    def sql(self, statement: str) -> dict[str, Any]:
        """Run one SQL statement.

        Returns ``{column_schemas, rows, records, row_count}``; a statement that
        fails to plan (unknown table, bad syntax) is HTTP 400 with
        ``{"code", "error"}`` and comes back as ``success: False``.
        """
        text = (statement or "").strip()
        if not text:
            return {"success": False, "error": "SQL statement is required."}
        try:
            response = self._get_client().post(
                f"{self._base_url()}{SQL_PATH}",
                headers=self._headers(),
                params=self._params(),
                data={"sql": text},
            )
        except httpx.HTTPError as exc:
            return {"success": False, "error": _transport_error(type(exc).__name__)}
        if response.status_code != HTTPStatus.OK:
            return failure(response)
        try:
            payload = response.json()
        except ValueError:
            return {"success": False, "error": "GreptimeDB returned a non-JSON response."}
        if isinstance(payload, dict) and payload.get("error"):
            return {"success": False, "error": error_message(response.text)}
        # A 200 whose body is not a record set (a proxy's JSON error page, a
        # gateway "temporarily unavailable") must not read as "no rows".
        if not has_record_set(payload):
            snippet = response.text.strip().replace("\n", " ")[:120]
            return {
                "success": False,
                "error": f"GreptimeDB returned HTTP 200 without a record set ({snippet!r})",
                "status_code": HTTPStatus.OK,
            }
        column_schemas = column_schemas_from_sql_payload(payload)
        rows = rows_from_sql_payload(payload)
        if rows and (not column_schemas or any(len(row) != len(column_schemas) for row in rows)):
            return {
                "success": False,
                "error": (
                    "GreptimeDB returned rows that do not match their column schema "
                    f"({len(column_schemas)} columns, {len(rows)} rows)"
                ),
                "status_code": HTTPStatus.OK,
            }
        return {
            "success": True,
            "column_schemas": column_schemas,
            "rows": rows,
            "records": rows_as_records(column_schemas, rows),
            "row_count": len(rows),
        }

    def promql_range(
        self,
        query: str,
        *,
        minutes: int,
        step_seconds: int,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, Any]:
        """Query a range vector at *step_seconds* resolution over an absolute or relative window.

        Without *start*/*end* the window is the last *minutes*; with them it is
        ``[start, end)`` (``end`` defaults to now).
        """
        if start is not None:
            start, end = start, (end or datetime.now(UTC))
        else:
            start, end = time_bounds(minutes)
        # Fractional epoch seconds keep subsecond bounds; GreptimeDB accepts them
        # and the SQL builders keep the same precision.
        start_unix, end_unix = repr(float(start.timestamp())), repr(float(end.timestamp()))
        step = f"{max(int(step_seconds), 1)}s"
        # 0.x: /v1/promql/range (Prometheus shape). 1.x: /v1/promql with the same window.
        return self._promql(
            PROMQL_RANGE_PATH,
            {"query": query, "start": start_unix, "end": end_unix, "step": step},
            PROMQL_PATH,
            {"query": query, "start": start_unix, "end": end_unix, "step": step},
        )

    def promql_query(self, query: str) -> dict[str, Any]:
        """Query an instant vector at the current time."""
        now = str(int(datetime.now(UTC).timestamp()))
        # 0.x: /v1/promql?query&time. 1.x: the same path needs start=end=now.
        return self._promql(
            PROMQL_PATH,
            {"query": query, "time": now},
            PROMQL_PATH,
            {"query": query, "start": now, "end": now, "step": f"{DEFAULT_PROMQL_STEP_SECONDS}s"},
        )

    def _promql(
        self,
        legacy_path: str,
        legacy_params: dict[str, str],
        fallback_path: str,
        fallback_params: dict[str, str],
    ) -> dict[str, Any]:
        query = (legacy_params.get("query") or "").strip()
        if not query:
            return {"success": False, "error": "PromQL query is required."}
        base = self._base_url()
        try:
            client = self._get_client()
            response = self._get_bounded(
                client, f"{base}{legacy_path}", {**self._params(), **legacy_params}
            )
            if isinstance(response, httpx.Response) and self._needs_current_promql_route(response):
                response = self._get_bounded(
                    client, f"{base}{fallback_path}", {**self._params(), **fallback_params}
                )
        except httpx.HTTPError as exc:
            return {"success": False, "error": _transport_error(type(exc).__name__)}
        if not isinstance(response, httpx.Response):
            return {"success": False, "error": response}
        if response.status_code != HTTPStatus.OK:
            return failure(response)
        try:
            return parse_promql_payload(response.json())
        except ValueError:
            return {"success": False, "error": "GreptimeDB returned a non-JSON response."}

    def _get_bounded(
        self, client: httpx.Client, url: str, params: dict[str, str]
    ) -> httpx.Response | str:
        """GET *url* streaming, refusing a body larger than ``GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES``.

        The series cap is applied after parsing, so a broad query (thousands of
        series) would otherwise be downloaded and grouped in full before most of
        it is dropped. Bounding the bytes read bounds the work; the error names
        the remedy. A non-200 body is read whole (error pages are small).
        """
        limit = GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES
        with client.stream("GET", url, headers=self._headers(), params=params) as response:
            if response.status_code != HTTPStatus.OK:
                response.read()
                return httpx.Response(
                    status_code=response.status_code,
                    headers=response.headers,
                    content=response.content,
                    request=response.request,
                )
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > limit:
                    return (
                        f"PromQL response exceeded {limit // (1024 * 1024)} MiB before it was fully read; "
                        "narrow the query (more specific label selectors, a larger step, or a shorter window)"
                    )
                chunks.append(chunk)
            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                content=b"".join(chunks),
                request=response.request,
            )

    @staticmethod
    def _needs_current_promql_route(response: httpx.Response) -> bool:
        """True when the legacy route is absent and the 1.x form should be tried.

        1.x answers 404 for ``/v1/promql/range`` and 400 ``missing field start``
        for an instant-style ``/v1/promql`` call; both mean the same thing here.
        A genuine 400 for any other reason is the server's verdict on the query.
        """
        if response.status_code == HTTPStatus.NOT_FOUND:
            return True
        return (
            response.status_code == HTTPStatus.BAD_REQUEST
            and b"missing field `start`" in response.content
        )


__all__ = [
    "DEFAULT_PROMQL_STEP_SECONDS",
    "GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES",
    "HEALTH_PATH",
    "PROMQL_PATH",
    "PROMQL_RANGE_PATH",
    "PROBE_SQL",
    "SQL_PATH",
    "GreptimeDBClient",
    "failure",
    "select_one_problem",
    "time_bounds",
]
