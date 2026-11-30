"""GreptimeDB config model, classifier, and env loading."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from integrations.greptimedb import classify
from integrations.greptimedb.config import (
    DEFAULT_GREPTIMEDB_LOGS_TABLE,
    DEFAULT_GREPTIMEDB_TRACES_TABLE,
    GREPTIMEDB_MAX_RESULTS_HARD_CAP,
    GreptimeDBConfig,
    build_greptimedb_config,
    clamp_limit,
    greptimedb_config_from_env,
    greptimedb_extract_params,
    greptimedb_is_available,
)


def test_endpoint_is_normalized() -> None:
    cfg = build_greptimedb_config({"endpoint": " http://greptimedb.internal:4000/ "})
    assert cfg.endpoint == "http://greptimedb.internal:4000"
    with pytest.raises(ValueError):
        build_greptimedb_config({"endpoint": "http://greptimedb.internal:4000", "token": "gone"})


def test_table_defaults_apply_when_blank() -> None:
    cfg = build_greptimedb_config({"endpoint": "http://localhost:4000", "logs_table": "  "})
    assert cfg.logs_table == DEFAULT_GREPTIMEDB_LOGS_TABLE
    assert cfg.traces_table == DEFAULT_GREPTIMEDB_TRACES_TABLE


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_results", GREPTIMEDB_MAX_RESULTS_HARD_CAP + 1),
        ("max_results", 0),
        ("timeout_seconds", 0),
    ],
)
def test_out_of_range_numbers_are_rejected(field: str, value: int) -> None:
    with pytest.raises(ValueError):
        build_greptimedb_config({"endpoint": "http://localhost:4000", field: value})


def test_unknown_keys_are_rejected() -> None:
    with pytest.raises(ValueError):
        build_greptimedb_config({"endpoint": "http://localhost:4000", "url": "typo"})


_FULL = {
    "endpoint": "http://greptimedb.internal:4000",
    "database": "public",
    "username": "greptime",
    "password": "pw",
}


@pytest.mark.parametrize(
    ("credentials", "configured", "conflict_fragment"),
    [
        (_FULL, True, None),
        ({**_FULL, "password": ""}, False, "both username and password"),
        ({**_FULL, "username": ""}, False, "both username and password"),
        ({**_FULL, "database": ""}, False, None),
        ({**_FULL, "endpoint": ""}, False, None),
        ({"username": "u", "password": "p"}, False, None),
    ],
)
def test_configuration_matrix(
    credentials: dict[str, str], configured: bool, conflict_fragment: str | None
) -> None:
    """Host, database, username and password are all required; basic auth is all-or-nothing."""
    cfg = build_greptimedb_config(credentials)
    assert cfg.is_configured is configured
    conflict = cfg.auth_conflict()
    if conflict_fragment is None:
        assert conflict is None
    else:
        assert conflict is not None and conflict_fragment in conflict


def test_classify_publishes_only_a_configured_record() -> None:
    cfg, key = classify({**_FULL, "junk": 1}, "rec-1")
    assert key == "greptimedb"
    assert cfg is not None
    assert cfg.integration_id == "rec-1"
    assert cfg.password == "pw"

    assert classify({"endpoint": "http://localhost:4000"}, "rec-2") == (None, None)
    assert classify({**_FULL, "database": ""}, "rec-3") == (None, None)
    assert classify({**_FULL, "password": ""}, "rec-4") == (None, None)


def test_classify_reports_and_skips_an_invalid_record() -> None:
    reported: list[tuple[str, str]] = []

    def _report(exc: BaseException, *, logger: Any, integration: str, record_id: str) -> None:
        reported.append((integration, record_id))

    import integrations.greptimedb.config as config_module

    with patch.object(config_module, "report_classify_failure", _report):
        assert classify({"endpoint": "http://localhost:4000", "max_results": 0}, "rec-4") == (
            None,
            None,
        )
    assert reported == [("greptimedb", "rec-4")]


def test_config_from_env_requires_an_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GREPTIMEDB_DATABASE",
        "GREPTIMEDB_USERNAME",
        "GREPTIMEDB_PASSWORD",
        "GREPTIMEDB_LOGS_TABLE",
        "GREPTIMEDB_TRACES_TABLE",
        "GREPTIMEDB_TIMEOUT_SECONDS",
        "GREPTIMEDB_MAX_RESULTS",
        "GREPTIMEDB_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    assert greptimedb_config_from_env() is None

    monkeypatch.setenv("GREPTIMEDB_URL", "http://localhost:4000/")
    monkeypatch.setenv("GREPTIMEDB_USERNAME", "greptime")
    monkeypatch.setenv("GREPTIMEDB_PASSWORD", "s3cret")
    monkeypatch.setenv("GREPTIMEDB_DATABASE", "metrics")
    monkeypatch.setenv("GREPTIMEDB_LOGS_TABLE", "app_logs")
    monkeypatch.setenv("GREPTIMEDB_TRACES_TABLE", "traces.spans")
    monkeypatch.setenv("GREPTIMEDB_TIMEOUT_SECONDS", "not-a-number")
    monkeypatch.setenv("GREPTIMEDB_MAX_RESULTS", "42")
    cfg = greptimedb_config_from_env()
    assert cfg is not None
    assert cfg.endpoint == "http://localhost:4000"
    assert cfg.is_configured and cfg.username == "greptime"
    assert cfg.password == "s3cret"
    assert cfg.database == "metrics"
    assert cfg.logs_table == "app_logs"
    assert cfg.traces_table == "traces.spans"
    assert cfg.timeout_seconds == 10.0
    assert cfg.max_results == 42


def test_clamp_limit_honours_config_cap_and_hard_cap() -> None:
    assert clamp_limit(10, 100) == 10
    assert clamp_limit(500, 100) == 100
    assert clamp_limit(500, 1000) == GREPTIMEDB_MAX_RESULTS_HARD_CAP
    assert clamp_limit(0, 100) == 1


def test_availability_and_extract_params_read_the_resolved_source() -> None:
    assert greptimedb_is_available({}) is False
    assert greptimedb_is_available({"greptimedb": {"endpoint": "x"}}) is False
    source = {
        "greptimedb": {
            "connection_verified": True,
            "endpoint": "http://greptimedb.internal:4000",
            "database": "prod",
            "username": "greptime",
            "password": "pw",
            "logs_table": "",
            "traces_table": "",
            "max_results": 50,
        }
    }
    assert greptimedb_is_available(source) is True
    params = greptimedb_extract_params(source)
    assert params["endpoint"] == "http://greptimedb.internal:4000"
    assert params["database"] == "prod"
    assert params["username"] == "greptime" and params["password"] == "pw"
    assert "token" not in params
    assert params["logs_table"] == DEFAULT_GREPTIMEDB_LOGS_TABLE
    assert params["traces_table"] == DEFAULT_GREPTIMEDB_TRACES_TABLE
    assert params["max_results"] == 50
    assert params["timeout_seconds"] == 10.0
    assert GreptimeDBConfig.model_validate(params).is_configured


def test_classify_lives_in_config_and_is_re_exported_by_the_facade() -> None:
    # The contributor guide puts classify() in config.py; the facade only re-exports it.
    import integrations.greptimedb as facade
    import integrations.greptimedb.config as config_module

    assert config_module.classify is facade.classify
    assert facade.classify.__module__ == "integrations.greptimedb.config"
    assert "classify" in facade.__all__
    assert not hasattr(facade, "report_classify_failure")
