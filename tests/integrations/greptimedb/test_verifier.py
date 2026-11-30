"""GreptimeDB verifier and setup spec: cross-field rules, registration, persistence."""

from __future__ import annotations

import dataclasses
from typing import Any
from unittest.mock import patch

import pytest

from integrations import setup_flow
from integrations.greptimedb import GREPTIMEDB_SETUP
from integrations.greptimedb.config import GreptimeDBConfig, resolve_config
from integrations.greptimedb.setup import (
    DATABASE_FIELD,
    ENDPOINT_FIELD,
    PASSWORD_FIELD,
    USERNAME_FIELD,
)
from integrations.probes import ProbeResult
from integrations.verification import get_verifier
from integrations.verify import register_all_verifiers

register_all_verifiers()

_SERVICE = "greptimedb"
_FULL = {
    ENDPOINT_FIELD: "http://greptimedb.internal:4000",
    DATABASE_FIELD: "prod",
    USERNAME_FIELD: "greptime",
    PASSWORD_FIELD: "pw",
}


def _verify(config: dict[str, Any], probe: ProbeResult | None = None) -> dict[str, str]:
    """Run the registered verifier with the client's probe replaced by *probe*."""

    class _FakeClient:
        def __init__(self, _config: GreptimeDBConfig) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def probe_access(self) -> ProbeResult:
            assert probe is not None, "the probe must not run for an unusable config"
            return probe

    import integrations.greptimedb.verifier as module

    with patch.object(module, "GreptimeDBClient", _FakeClient):
        verifier = get_verifier(_SERVICE)
        assert verifier is not None, "verify_greptimedb must be registered under 'greptimedb'"
        return verifier("test", config)


def test_verifier_is_registered() -> None:
    assert get_verifier(_SERVICE) is not None


def test_missing_config_is_missing_not_failed() -> None:
    row = _verify({})
    assert row["status"] == "missing"
    assert all(
        name in row["detail"]
        for name in (
            "GREPTIMEDB_URL",
            "GREPTIMEDB_DATABASE",
            "GREPTIMEDB_USERNAME",
            "GREPTIMEDB_PASSWORD",
        )
    )
    assert row["service"] == _SERVICE and row["source"] == "test"


def test_invalid_config_shape_is_missing() -> None:
    row = _verify({**_FULL, "max_results": 0})
    assert row["status"] == "missing"


@pytest.mark.parametrize("half", [{USERNAME_FIELD: "u"}, {PASSWORD_FIELD: "p"}])
def test_half_basic_auth_fails_without_probing(half: dict[str, str]) -> None:
    row = _verify({ENDPOINT_FIELD: "http://greptimedb.internal:4000", **half})
    assert row["status"] == "failed"
    assert "both username and password" in row["detail"]


@pytest.mark.parametrize(
    ("missing", "status"),
    [
        (DATABASE_FIELD, "missing"),  # a complete credential pair but no database
        (USERNAME_FIELD, "failed"),  # a half credential pair is incoherent, not merely incomplete
        (PASSWORD_FIELD, "failed"),
    ],
)
def test_every_connection_field_is_required_before_probing(missing: str, status: str) -> None:
    row = _verify({k: v for k, v in _FULL.items() if k != missing})
    assert row["status"] == status
    assert (
        ("incomplete" in row["detail"])
        if status == "missing"
        else ("both username and password" in row["detail"])
    )


@pytest.mark.parametrize(
    ("probe", "status"),
    [
        (
            ProbeResult.passed(
                "Connected to GreptimeDB at http://greptimedb.internal:4000 (SELECT 1 ok)."
            ),
            "passed",
        ),
        (ProbeResult.failed("GreptimeDB rejected the basic credentials (HTTP 401)."), "failed"),
    ],
)
def test_usable_config_is_probed_and_the_verdict_passed_through(
    probe: ProbeResult, status: str
) -> None:
    row = _verify(_FULL, probe)
    assert row["status"] == status
    assert row["detail"] == probe.detail


def test_setup_spec_asks_for_host_database_username_password_only_and_persists_every_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert GREPTIMEDB_SETUP.service == _SERVICE
    # No auth picker: always the same four answers, all required. Table names,
    # Timeouts and row caps are env-only settings, not prompts.
    assert GREPTIMEDB_SETUP.mode_prompt == "" and GREPTIMEDB_SETUP.modes == ()
    assert [f.name for f in GREPTIMEDB_SETUP.fields] == [
        ENDPOINT_FIELD,
        DATABASE_FIELD,
        USERNAME_FIELD,
        PASSWORD_FIELD,
    ]
    assert all(f.required for f in GREPTIMEDB_SETUP.fields)
    assert all(f.env_var for f in GREPTIMEDB_SETUP.fields)
    assert next(f for f in GREPTIMEDB_SETUP.fields if f.name == PASSWORD_FIELD).secret is True
    assert "cloud" not in " ".join(f.question for f in GREPTIMEDB_SETUP.fields).lower()
    assert "token" not in " ".join(f.question for f in GREPTIMEDB_SETUP.fields).lower()

    stored: list[tuple[str, dict[str, Any]]] = []
    keyring: list[tuple[str, str]] = []
    env: list[dict[str, str]] = []
    monkeypatch.setattr(setup_flow, "upsert_integration", lambda s, p: stored.append((s, p)))
    monkeypatch.setattr(setup_flow, "sync_env_secret", lambda k, v: keyring.append((k, v)))
    monkeypatch.setattr(setup_flow, "sync_env_values", lambda values, **_: env.append(dict(values)))
    monkeypatch.setattr(setup_flow, "push_webapp_org_integration", lambda *_a, **_k: None)
    spec = dataclasses.replace(GREPTIMEDB_SETUP, verify=None)

    outcome = setup_flow.apply_setup(spec, _FULL)

    assert outcome.ok, outcome.detail
    service, payload = stored[0]
    assert service == _SERVICE
    assert payload["credentials"] == _FULL
    # The password goes to the keyring tier; host, database and username to .env.
    assert keyring == [("GREPTIMEDB_PASSWORD", "pw")]
    assert env == [
        {
            "GREPTIMEDB_URL": "http://greptimedb.internal:4000",
            "GREPTIMEDB_DATABASE": "prod",
            "GREPTIMEDB_USERNAME": "greptime",
        }
    ]


@pytest.mark.parametrize("missing", [DATABASE_FIELD, USERNAME_FIELD, PASSWORD_FIELD])
def test_setup_refuses_a_blank_connection_field(missing: str) -> None:
    outcome = setup_flow.apply_setup(
        dataclasses.replace(GREPTIMEDB_SETUP, verify=None),
        {k: ("" if k == missing else v) for k, v in _FULL.items()},
    )
    assert outcome.ok is False and "is required" in outcome.detail


def test_setup_rejects_an_endpoint_without_scheme() -> None:
    field = next(f for f in GREPTIMEDB_SETUP.fields if f.name == ENDPOINT_FIELD)
    assert field.validate is not None
    assert field.validate("greptimedb.internal") is not None
    assert field.validate("http://localhost:4000") is None


def test_setup_verification_resolves_optional_settings_the_same_way_runtime_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custom timeout or row cap set in the environment must be honoured by the probe
    ``apply_setup`` runs, not only later at runtime."""
    monkeypatch.setenv("GREPTIMEDB_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("GREPTIMEDB_MAX_RESULTS", "5")
    monkeypatch.setenv("GREPTIMEDB_LOGS_TABLE", "service_logs")
    monkeypatch.delenv("GREPTIMEDB_INSTANCES", raising=False)
    seen: list[GreptimeDBConfig] = []

    class _RecordingClient:
        def __init__(self, config: GreptimeDBConfig) -> None:
            seen.append(config)

        def __enter__(self) -> _RecordingClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def probe_access(self) -> ProbeResult:
            return ProbeResult.passed("Connected")

    import integrations.greptimedb.verifier as module

    verifier = get_verifier(_SERVICE)
    assert verifier is not None
    with patch.object(module, "GreptimeDBClient", _RecordingClient):
        row = verifier("setup", _FULL)
    assert row["status"] == "passed", row
    assert seen[0].timeout_seconds == 2.5 and seen[0].max_results == 5
    assert seen[0].logs_table == "service_logs"
    assert seen[0].username == "greptime" and seen[0].password == "pw"


def test_setup_apply_setup_probe_sees_env_optional_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GREPTIMEDB_TIMEOUT_SECONDS", "2.5")
    monkeypatch.delenv("GREPTIMEDB_INSTANCES", raising=False)
    probed: list[dict[str, Any]] = []

    def _verify(_source: str, config: dict[str, Any]) -> dict[str, str]:
        probed.append(resolve_config(config).model_dump())
        return {"status": "passed", "detail": "Connected"}

    monkeypatch.setattr(setup_flow, "upsert_integration", lambda *_a, **_k: None)
    monkeypatch.setattr(setup_flow, "sync_env_secret", lambda *_a, **_k: None)
    monkeypatch.setattr(setup_flow, "sync_env_values", lambda *_a, **_k: None)
    monkeypatch.setattr(setup_flow, "push_webapp_org_integration", lambda *_a, **_k: None)
    outcome = setup_flow.apply_setup(dataclasses.replace(GREPTIMEDB_SETUP, verify=_verify), _FULL)
    assert outcome.ok, outcome.detail
    assert probed[0]["timeout_seconds"] == 2.5
