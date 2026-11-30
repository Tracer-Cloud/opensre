"""`opensre integrations setup greptimedb` through the real CLI handler."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

import integrations.greptimedb.setup as greptimedb_setup
from integrations import cli, setup_flow
from integrations import setup_flow as setup_flow_module
from integrations.greptimedb.setup import (
    DATABASE_FIELD,
    ENDPOINT_FIELD,
    PASSWORD_FIELD,
    USERNAME_FIELD,
)

_ANSWERS = {
    ENDPOINT_FIELD: "http://greptimedb.internal:4000",
    DATABASE_FIELD: "public",
    USERNAME_FIELD: "greptime",
    PASSWORD_FIELD: "pw",
}


class _Run:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str, bool]] = []
        self.verified: list[dict[str, Any]] = []
        self.store: list[tuple[str, dict[str, Any]]] = []
        self.keyring: list[tuple[str, str]] = []
        self.env: list[dict[str, str]] = []


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> _Run:
    state = _Run()
    monkeypatch.setattr("integrations.store.get_integration", lambda _service: None)
    monkeypatch.setattr(
        setup_flow_module, "upsert_integration", lambda s, p: state.store.append((s, p))
    )
    monkeypatch.setattr(setup_flow, "sync_env_secret", lambda k, v: state.keyring.append((k, v)))
    monkeypatch.setattr(
        setup_flow, "sync_env_values", lambda values, **_kw: state.env.append(dict(values))
    )
    monkeypatch.setattr(setup_flow, "push_webapp_org_integration", lambda *_a, **_k: None)
    return state


def _drive(monkeypatch: pytest.MonkeyPatch, run: _Run, answers: dict[str, str]) -> None:
    def _fake_verify(_source: str, config: dict[str, Any]) -> dict[str, str]:
        run.verified.append(dict(config))
        return {"status": "passed", "detail": "Connected"}

    spec = dataclasses.replace(greptimedb_setup.GREPTIMEDB_SETUP, verify=_fake_verify)
    monkeypatch.setattr(greptimedb_setup, "GREPTIMEDB_SETUP", spec)
    # No picker is shown: a _select call would fail the test.
    monkeypatch.setattr(cli, "_select", lambda *_a, **_k: pytest.fail("no auth picker expected"))
    queue = iter(answers.get(field.name, "") for field in spec.fields if not field.is_constant)

    def _fake_p(label: str, default: str = "", secret: bool = False) -> str:
        run.asked.append((label, default, secret))
        return next(queue, "") or default

    monkeypatch.setattr(cli, "_p", _fake_p)
    cli._setup_greptimedb()


def test_setup_always_prompts_for_host_database_username_password(
    monkeypatch: pytest.MonkeyPatch, run: _Run
) -> None:
    _drive(monkeypatch, run, _ANSWERS)

    labels = [label for label, _default, _secret in run.asked]
    assert labels == [
        "GreptimeDB host (HTTP endpoint, e.g. http://greptimedb.internal:4000)",
        "Database name",
        "Username",
        "Password",
    ]
    # Only the password is masked while typed.
    assert {label: secret for label, _default, secret in run.asked}["Password"] is True
    assert [secret for _label, _d, secret in run.asked if not secret] == [False, False, False]

    credentials = run.store[0][1]["credentials"]
    assert credentials == _ANSWERS
    assert run.keyring == [("GREPTIMEDB_PASSWORD", "pw")]
    assert run.env == [
        {
            "GREPTIMEDB_URL": "http://greptimedb.internal:4000",
            "GREPTIMEDB_DATABASE": "public",
            "GREPTIMEDB_USERNAME": "greptime",
        }
    ]
    assert run.verified[0] == _ANSWERS
