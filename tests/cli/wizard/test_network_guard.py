"""Regression tests for the wizard network guard's loopback allowlist.

On Windows, ``ProactorEventLoop`` builds its self-pipe from
``socket.socketpair``, whose pure-Python fallback reaches the listener it just
bound on ``127.0.0.1`` through ``connect()``. Blocking every ``connect`` breaks
every asyncio event loop there, so the guard must allow loopback while still
rejecting anything that leaves the host.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

from tests.cli.wizard.conftest import LiveNetworkCallBlocked

_OUTBOUND = ("192.0.2.1", 443)  # TEST-NET-1, never routable


def test_connect_to_outbound_address_is_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(LiveNetworkCallBlocked):
            sock.connect(_OUTBOUND)


def test_connect_ex_to_outbound_address_is_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(LiveNetworkCallBlocked):
            sock.connect_ex(_OUTBOUND)


def test_create_connection_to_outbound_address_is_blocked() -> None:
    with pytest.raises(LiveNetworkCallBlocked):
        socket.create_connection(_OUTBOUND, timeout=1)


def test_connect_to_loopback_is_allowed() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.connect(listener.getsockname())


def test_event_loop_can_be_created() -> None:
    loop = asyncio.new_event_loop()
    loop.close()
