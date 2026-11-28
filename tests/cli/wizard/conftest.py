"""Socket-level guard: no wizard test may open a real outbound connection.

The onboarding wizard validates LLM credentials with a *live* provider request
(``validate_provider_credentials``, ``surfaces/shared/llm_setup/validation.py``). Every
wizard test that walks the API-key path must therefore stub that call out. The
danger is that a *mis-patched* stub fails open rather than closed:

* ``pytest.ini`` declares no network blocking and ``pytest-socket`` is not a
  dependency, so nothing else in this repo stops an outbound request.
* ``validation.py`` caches the provider SDK classes in module globals via its
  lazy ``_load_anthropic_client`` / ``_load_openai_client`` helpers. As
  ``tests/cli/wizard/test_validation.py`` already documents, those loaders can
  silently overwrite a monkeypatched client with the *real* SDK.
* ``tests/conftest.py`` loads ``.env`` with ``override=True``, and developer
  machines routinely export ``ANTHROPIC_API_KEY`` / ``OPENAI_API_KEY``. A real
  credential is therefore usually within reach of the test process.

Combined, a test that patches the wrong name (e.g. patching
``validation.validate_provider_credentials`` while ``flow`` holds its own
imported reference) would quietly call ``api.anthropic.com`` with a live key and
still go **green** — passing for the wrong reason and making the assertions
above it vacuous.

This fixture removes that failure mode: any attempt to open a socket during a
wizard test raises a loud ``LiveNetworkCallBlocked`` naming the fix.

The sole exception is the loopback ``connect`` performed by
``socket.socketpair()`` on Windows, where CPython's fallback builds the pair
over TCP and ``ProactorEventLoop`` needs it to create any asyncio event loop.
The exception is scoped to the duration of ``socketpair()`` itself: an explicit
loopback connect (e.g. to a local LiteLLM gateway) is still blocked, because
loopback alone does not guarantee that a live provider request is not made.
On Unix ``socketpair()`` is a native syscall and never calls ``connect``.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
from typing import Any, Never

import pytest

_MESSAGE = (
    "A wizard test attempted a real outbound network connection. "
    "Wizard tests must never touch the network: stub the live provider probe with "
    'monkeypatch.setattr(flow, "validate_provider_credentials", ...) '
    "— patching the name as imported into the module under test, not the module it "
    "was defined in. See tests/cli/wizard/conftest.py."
)

_LOOPBACK_HOSTNAMES = frozenset({"localhost", "ip6-localhost", "ip6-loopback"})
_socketpair_depth = threading.local()


def _in_socketpair() -> bool:
    return getattr(_socketpair_depth, "depth", 0) > 0


def _is_loopback(address: object) -> bool:
    """Return True only for addresses that cannot route off this host.

    Handles the ``(host, port)`` tuple, bare host string and bracketed IPv6
    forms accepted by ``socket.connect``. Unknown or malformed values are
    treated as non-loopback so the guard fails closed.
    """
    host = address[0] if isinstance(address, (tuple, list)) and address else address
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(host, str):
        return False
    host = host.strip().strip("[]").lower()
    if host in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class LiveNetworkCallBlocked(BaseException):
    """Raised when a wizard test tries to open a real socket.

    Deliberately derives from ``BaseException``, **not** ``Exception``.

    The provider SDKs wrap transport failures: ``anthropic`` and ``openai`` both
    catch ``Exception`` around the request and re-raise it as
    ``APIConnectionError("Connection error.")``. An ``Exception``-derived guard
    (e.g. a plain ``AssertionError``) is therefore *swallowed* by the very code
    path it exists to police, and a mis-patched test sees a tidy
    ``ValidationResult(ok=False, detail="Validation request failed: ...")``
    instead of a crash — which a failure-path test would happily accept, passing
    for exactly the wrong reason.

    Deriving from ``BaseException`` puts this outside every ``except Exception``
    in the SDK stack, so a blocked connection always surfaces as a hard test
    error that names the fix.
    """


@pytest.fixture(autouse=True)
def _no_live_provider_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if any wizard test opens a real socket."""

    original_connect = socket.socket.connect
    original_socketpair = socket.socketpair

    def _boom(*_args: object, **_kwargs: object) -> Never:
        raise LiveNetworkCallBlocked(_MESSAGE)

    def guarded_socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        depth = getattr(_socketpair_depth, "depth", 0)
        _socketpair_depth.depth = depth + 1
        try:
            return original_socketpair(*args, **kwargs)
        finally:
            _socketpair_depth.depth = depth

    def guarded_connect(sock: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_socketpair() and _is_loopback(address):
            return original_connect(sock, address, *args, **kwargs)
        return _boom(address)

    def guarded_connect_ex(sock: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        return _boom(address)

    def guarded_create_connection(address: object, *args: Any, **kwargs: Any) -> Any:
        return _boom(address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "socketpair", guarded_socketpair)
