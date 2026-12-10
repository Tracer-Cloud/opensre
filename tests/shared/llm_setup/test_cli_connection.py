from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock

import click
import pytest
from rich.console import Console

from integrations.llm_cli.base import CLIProbe
from surfaces.shared.llm_setup import connection
from surfaces.shared.llm_setup.catalog import PROVIDER_BY_VALUE
from surfaces.shared.llm_setup.persist import AuthSetupError


def test_connect_kimi_runs_oauth_login_then_uses_the_stored_cli_credentials(
    monkeypatch,
) -> None:
    adapter = MagicMock()
    adapter.detect.side_effect = [
        CLIProbe(
            installed=True,
            version="2.9.1",
            logged_in=False,
            bin_path="/usr/bin/kimi",
            detail="Not logged in. Run: kimi login",
        ),
        CLIProbe(
            installed=True,
            version="2.9.1",
            logged_in=True,
            bin_path="/usr/bin/kimi",
            detail="Authenticated via Kimi Code OAuth subscription.",
        ),
    ]
    provider = replace(PROVIDER_BY_VALUE["kimi"], adapter_factory=lambda: adapter)
    monkeypatch.setattr(connection, "provider_for_profile", lambda _profile: provider)
    monkeypatch.setattr(connection, "repl_tty_interactive", lambda: True)
    monkeypatch.setattr(connection, "repl_choose_one", lambda **_kwargs: "cancel")
    monkeypatch.setattr(connection, "save_provider_auth_record", lambda **_kwargs: None)
    monkeypatch.setattr("surfaces.shared.llm_setup.handoff.notify_setup", lambda **_kwargs: None)

    result = connection.connect_provider(Console(), "kimi", open_browser=True)

    adapter.login.assert_called_once_with()
    assert adapter.detect.call_count == 2
    assert result.provider == "kimi"
    assert result.source == "cli"
    assert result.detail == "Authenticated via Kimi Code OAuth subscription."


def test_non_interactive_connect_does_not_start_oauth(monkeypatch) -> None:
    adapter = MagicMock()
    adapter.detect.return_value = CLIProbe(
        installed=True,
        version="2.9.1",
        logged_in=False,
        bin_path="/usr/bin/kimi",
        detail="Not logged in. Run: kimi login",
    )
    adapter.auth_hint = "Run: kimi login"
    provider = replace(PROVIDER_BY_VALUE["kimi"], adapter_factory=lambda: adapter)
    monkeypatch.setattr(connection, "provider_for_profile", lambda _profile: provider)
    monkeypatch.setattr(connection, "repl_tty_interactive", lambda: False)

    with pytest.raises(AuthSetupError, match="kimi login"):
        connection.connect_provider(Console(), "kimi", open_browser=False)

    adapter.login.assert_not_called()


def test_no_browser_connect_does_not_start_oauth(monkeypatch) -> None:
    adapter = MagicMock()
    adapter.detect.return_value = CLIProbe(
        installed=True,
        version="2.9.1",
        logged_in=False,
        bin_path="/usr/bin/kimi",
        detail="Not logged in. Run: kimi login",
    )
    adapter.auth_hint = "Run: kimi login"
    provider = replace(PROVIDER_BY_VALUE["kimi"], adapter_factory=lambda: adapter)
    monkeypatch.setattr(connection, "provider_for_profile", lambda _profile: provider)
    monkeypatch.setattr(connection, "repl_tty_interactive", lambda: True)

    with pytest.raises(AuthSetupError, match="browser"):
        connection.connect_provider(Console(), "kimi", open_browser=False)

    adapter.login.assert_not_called()


def test_unchanged_auth_after_login_returns_to_retry_menu(monkeypatch) -> None:
    adapter = MagicMock()
    adapter.detect.return_value = CLIProbe(
        installed=True,
        version="2.9.1",
        logged_in=False,
        bin_path="/usr/bin/kimi",
        detail="Not logged in. Run: kimi login",
    )
    adapter.auth_hint = "Run: kimi login"
    provider = replace(PROVIDER_BY_VALUE["kimi"], adapter_factory=lambda: adapter)
    monkeypatch.setattr(connection, "provider_for_profile", lambda _profile: provider)
    monkeypatch.setattr(connection, "repl_tty_interactive", lambda: True)
    choose = MagicMock(return_value="cancel")
    monkeypatch.setattr(connection, "repl_choose_one", choose)

    with pytest.raises(click.Abort):
        connection.connect_provider(Console(), "kimi", open_browser=True)

    adapter.login.assert_called_once_with()
    choose.assert_called_once()
