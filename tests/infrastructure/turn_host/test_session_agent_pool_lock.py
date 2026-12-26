"""Regression tests for SessionAgentPool lock preservation during drop_session()."""

from __future__ import annotations

import threading

from rich.console import Console

from infrastructure.turn_host.session_agents import SessionAgentPool


def test_drop_session_preserves_lock_while_turn_is_in_flight() -> None:
    pool = SessionAgentPool(console=Console())
    session_id = "test_session_1"
    entered_1 = threading.Event()
    release_1 = threading.Event()
    concurrent = False

    def turn_1() -> None:
        with pool._lock_for(session_id):
            entered_1.set()
            release_1.wait(timeout=2.0)

    t1 = threading.Thread(target=turn_1)
    t1.start()
    assert entered_1.wait(timeout=2.0)

    pool.drop_session(session_id)

    def turn_2() -> None:
        nonlocal concurrent
        with pool._lock_for(session_id):
            concurrent = True

    t2 = threading.Thread(target=turn_2)
    t2.start()
    t2.join(timeout=0.2)
    try:
        assert not concurrent, "Turn 2 entered concurrently with Turn 1!"
    finally:
        release_1.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

    assert concurrent
    assert session_id not in pool._session_locks
    assert session_id not in pool._session_claims


def test_drop_session_removes_idle_lock() -> None:
    pool = SessionAgentPool(console=Console())
    session_id = "idle_session"
    pool._session_locks[session_id] = threading.Lock()

    pool.drop_session(session_id)

    assert session_id not in pool._session_locks
