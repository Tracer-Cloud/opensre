"""GreptimeDB is wired into every registry the CLI, catalog, and banner read."""

from __future__ import annotations

from typing import Any

import pytest

from config import constants
from config.constants.exports import EXPORTS
from integrations import catalog
from integrations._catalog_impl import _CLASSIFIERS, load_env_integrations
from integrations.catalog import load_env_integration_services
from integrations.cli import _HANDLERS, setup_services
from integrations.effective_models import EffectiveIntegrations
from integrations.greptimedb import classify
from integrations.registry import (
    INTEGRATION_SPECS_BY_SERVICE,
    SUPPORTED_SETUP_SERVICES,
    SUPPORTED_VERIFY_SERVICES,
    service_key,
)

_SERVICE = "greptimedb"


def test_registry_spec_declares_setup_verify_and_aliases() -> None:
    spec = INTEGRATION_SPECS_BY_SERVICE[_SERVICE]
    assert spec.has_verifier and spec.direct_effective
    assert spec.setup_order is not None and spec.verify_order is not None
    assert _SERVICE in SUPPORTED_SETUP_SERVICES
    assert _SERVICE in SUPPORTED_VERIFY_SERVICES
    assert service_key("Greptime") == _SERVICE
    assert service_key("greptime db") == _SERVICE


def test_classifier_is_registered_and_publishes_a_verified_source() -> None:
    assert _CLASSIFIERS[_SERVICE] is classify
    cfg, key = classify(
        {
            "endpoint": "http://localhost:4000",
            "database": "public",
            "username": "greptime",
            "password": "pw",
        },
        "rec",
    )
    assert key == _SERVICE and cfg is not None
    effective = EffectiveIntegrations.model_validate(
        {_SERVICE: {"source": "env", "config": cfg.model_dump()}}
    )
    assert effective.greptimedb is not None
    assert effective.greptimedb.config["endpoint"] == "http://localhost:4000"


def test_cli_setup_handler_is_registered() -> None:
    assert _SERVICE in _HANDLERS
    assert _SERVICE in setup_services()


def test_env_loader_publishes_single_and_multi_instance_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GREPTIMEDB_URL", "http://localhost:4000")
    monkeypatch.setenv("GREPTIMEDB_USERNAME", "greptime")
    monkeypatch.setenv("GREPTIMEDB_PASSWORD", "pw")
    monkeypatch.setenv("GREPTIMEDB_DATABASE", "metrics")
    monkeypatch.delenv("GREPTIMEDB_INSTANCES", raising=False)

    records = [r for r in load_env_integrations() if r.get("service") == _SERVICE]
    assert len(records) == 1
    credentials = records[0]["credentials"]
    assert isinstance(credentials, dict)
    assert credentials["endpoint"] == "http://localhost:4000"
    assert credentials["username"] == "greptime" and credentials["password"] == "pw"
    assert credentials["database"] == "metrics"
    assert records[0]["status"] == "active"

    monkeypatch.setenv(
        "GREPTIMEDB_INSTANCES",
        '[{"name":"prod","endpoint":"http://greptimedb-prod.internal:4000","database":"prod","username":"greptime","password":"pw"}]',
    )
    records = [r for r in load_env_integrations() if r.get("service") == _SERVICE]
    assert len(records) == 1
    instances = records[0].get("instances")
    assert isinstance(instances, list) and instances[0]["name"] == "prod"


@pytest.mark.parametrize(
    "blank",
    ["GREPTIMEDB_DATABASE", "GREPTIMEDB_USERNAME", "GREPTIMEDB_PASSWORD"],
)
def test_env_loader_publishes_nothing_until_all_four_fields_are_set(
    monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    for name in ("GREPTIMEDB_DATABASE", "GREPTIMEDB_USERNAME", "GREPTIMEDB_PASSWORD"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("GREPTIMEDB_URL", "http://localhost:4000")
    monkeypatch.delenv(blank, raising=False)
    monkeypatch.delenv("GREPTIMEDB_INSTANCES", raising=False)
    assert [r for r in load_env_integrations() if r.get("service") == _SERVICE] == []


def test_banner_lists_env_configured_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GREPTIMEDB_URL", raising=False)
    monkeypatch.delenv("GREPTIMEDB_INSTANCES", raising=False)
    assert _SERVICE not in load_env_integration_services()
    monkeypatch.setenv("GREPTIMEDB_URL", "http://localhost:4000")
    assert _SERVICE in load_env_integration_services()
    assert catalog.load_env_integration_services is load_env_integration_services


def test_env_var_names_are_re_exported_from_the_constants_package() -> None:
    names = sorted(
        name
        for name in constants.__all__
        if name.startswith("GREPTIMEDB_") and name.endswith("_ENV")
    )
    assert names == [
        "GREPTIMEDB_DATABASE_ENV",
        "GREPTIMEDB_INSTANCES_ENV",
        "GREPTIMEDB_LOGS_TABLE_ENV",
        "GREPTIMEDB_MAX_RESULTS_ENV",
        "GREPTIMEDB_PASSWORD_ENV",
        "GREPTIMEDB_TIMEOUT_SECONDS_ENV",
        "GREPTIMEDB_TRACES_TABLE_ENV",
        "GREPTIMEDB_URL_ENV",
        "GREPTIMEDB_USERNAME_ENV",
    ]
    for name in names:
        assert EXPORTS.get(name) == "greptimedb", name
        assert getattr(constants, name) == name.removesuffix("_ENV")
    assert constants.GREPTIMEDB_INSTANCES_ENV == "GREPTIMEDB_INSTANCES"
    # Shared static constants live in the same leaf module and resolve through the same lazy loader.
    shared = [
        name
        for name in constants.__all__
        if name.startswith("GREPTIMEDB_") and not name.endswith("_ENV")
    ] + [name for name in constants.__all__ if name.startswith("DEFAULT_GREPTIMEDB_")]
    assert sorted(shared) == sorted(
        [
            "GREPTIMEDB_MAX_PROMQL_POINTS",
            "GREPTIMEDB_MAX_PROMQL_RESPONSE_BYTES",
            "GREPTIMEDB_MAX_RESULTS_HARD_CAP",
            "DEFAULT_GREPTIMEDB_LOGS_TABLE",
            "DEFAULT_GREPTIMEDB_MAX_RESULTS",
            "DEFAULT_GREPTIMEDB_PROMQL_STEP_SECONDS",
            "DEFAULT_GREPTIMEDB_TIMEOUT_SECONDS",
            "DEFAULT_GREPTIMEDB_TRACES_TABLE",
        ]
    )
    for name in shared:
        assert EXPORTS.get(name) == "greptimedb", name
    assert constants.GREPTIMEDB_MAX_RESULTS_HARD_CAP == 200
    assert constants.DEFAULT_GREPTIMEDB_LOGS_TABLE == "opentelemetry_logs"


def test_configured_services_sees_a_store_record(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = [
        {
            "service": _SERVICE,
            "status": "active",
            "credentials": {
                "endpoint": "http://x",
                "database": "public",
                "username": "u",
                "password": "p",
            },
        }
    ]
    monkeypatch.setattr("integrations.store.load_integrations", lambda: seen)
    monkeypatch.setattr("integrations.account_integrations.load_account_integrations", lambda: [])
    monkeypatch.setattr("integrations.member_integrations.turn_vault_records", lambda: [])
    assert _SERVICE in catalog.configured_integration_services()
