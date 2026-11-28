"""Regression tests for the wizard socket guard.

Two directions are pinned:

* every explicit connection (``connect`` / ``connect_ex`` /
  ``create_connection``), including loopback, must be blocked — a local
  gateway is still a live provider request;
* ``socket.socketpair()`` must work, because Windows ``ProactorEventLoop``
  uses it to build its self-pipe before any asyncio prompt test can run.

The autouse fixture in ``conftest.py`` is active in every test in this module,
so these calls exercise the real guard rather than a copy of it.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from typing import Any

import pytest

from .conftest import LiveNetworkCallBlocked, _is_loopback


@pytest.mark.parametrize(
    "operation",
    [
        lambda: socket.socket().connect(("example.com", 80)),
        lambda: socket.socket().connect_ex(("example.com", 80)),
        lambda: socket.create_connection(("example.com", 80)),
    ],
    ids=["connect", "connect_ex", "create_connection"],
)
def test_outbound_connections_are_still_blocked(operation: Callable[[], Any]) -> None:
    with pytest.raises(LiveNetworkCallBlocked):
        operation()


def test_explicit_loopback_connect_is_blocked() -> None:
    """A loopback address alone does not prove the request is not live."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.socket() as client:
            with pytest.raises(LiveNetworkCallBlocked):
                client.connect(("127.0.0.1", port))


def test_socketpair_works_under_guard() -> None:
    """Windows CPython implements socketpair() over a loopback TCP connect."""
    left, right = socket.socketpair()
    try:
        left.sendall(b"x")
        assert right.recv(1) == b"x"
    finally:
        left.close()
        right.close()


def test_loopback_ipv6_and_hostname_are_recognized() -> None:
    for address in ("127.0.0.1", "127.42.1.9", "::1", "[::1]", "localhost"):
        assert _is_loopback((address, 1234)), address
    for address in ("example.com", "8.8.8.8", "192.168.1.1"):
        assert not _is_loopback((address, 1234)), address


def test_asyncio_event_loop_can_be_created_under_guard() -> None:
    """Windows ProactorEventLoop needs a loopback socketpair; Unix does not."""
    loop = asyncio.new_event_loop()
    try:
        assert loop is not None
    finally:
        loop.close()
