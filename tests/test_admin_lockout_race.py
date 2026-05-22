"""
Phase 93 admin lockout race tests -- BACK-03 (admin half).
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MOLTGRID_DB"] = "test_admin_lockout_race.db"
os.environ["RATE_LIMIT_ENABLED"] = "false"

import threading
import time
import pytest
from unittest.mock import MagicMock
from fastapi import HTTPException

from routers import admin as admin_module
from routers.admin import _check_admin_lockout, _record_admin_failure


def make_mock_request(ip: str) -> MagicMock:
    """Return a mock FastAPI Request whose IP resolves to the given address.

    The admin lockout functions extract IP via:
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")

    Setting x-forwarded-for header to "" ensures the fallback path
    (request.client.host) is used, which returns the given IP.
    """
    req = MagicMock()
    # headers.get("x-forwarded-for", "") returns "" so split()[0].strip() == ""
    req.headers.get = MagicMock(return_value="")
    req.client.host = ip
    return req


def test_admin_lockout_concurrent():
    """Two threads calling _record_admin_failure for the same IP must both count.

    This is the RED signal before the lock is added: with unlocked code the
    read-modify-write can interleave so one append is silently dropped.
    After the GREEN fix (Task 2), this test must pass deterministically.
    """
    ip = "10.0.0.5"
    admin_module._admin_lockout.clear()

    barrier = threading.Barrier(2)
    errors = []

    def attempt():
        try:
            barrier.wait()
            _record_admin_failure(make_mock_request(ip))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=attempt)
    t2 = threading.Thread(target=attempt)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, f"Threads raised unexpected exceptions: {errors}"
    # Both appends must survive -- neither write was lost.
    count = len(admin_module._admin_lockout.get(ip, []))
    assert count == 2, (
        f"Expected 2 failure records for {ip}, got {count}. "
        "A concurrent write was lost -- the lock is missing or incorrect."
    )


def test_admin_lockout_check_concurrent():
    """Two threads calling _check_admin_lockout for an IP at the limit must both raise.

    Pre-seeds the dict with exactly _ADMIN_LOCKOUT_MAX timestamps so both
    threads encounter the blocked state simultaneously.
    """
    ip = "10.0.0.6"
    original_max = admin_module._ADMIN_LOCKOUT_MAX
    try:
        admin_module._ADMIN_LOCKOUT_MAX = 2
        admin_module._admin_lockout.clear()
        now = time.time()
        # Pre-seed two fresh timestamps for this IP -- at the new limit of 2.
        admin_module._admin_lockout[ip] = [now, now]

        barrier = threading.Barrier(2)
        raised = []
        errors = []

        def attempt():
            try:
                barrier.wait()
                _check_admin_lockout(make_mock_request(ip))
                raised.append(False)
            except HTTPException:
                raised.append(True)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=attempt)
        t2 = threading.Thread(target=attempt)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert not errors, f"Threads raised unexpected non-HTTPException: {errors}"
        assert len(raised) == 2, f"Expected 2 results, got {len(raised)}"
        assert all(raised), (
            f"Expected both threads to raise HTTPException 429, got: {raised}. "
            "A concurrent check read a stale list and let a blocked IP through."
        )
    finally:
        admin_module._ADMIN_LOCKOUT_MAX = original_max


def test_admin_lockout_triggers_at_max():
    """After 5 sequential _record_admin_failure calls, _check_admin_lockout raises 429."""
    ip = "10.0.0.7"
    admin_module._admin_lockout.clear()

    for _ in range(5):
        _record_admin_failure(make_mock_request(ip))

    assert len(admin_module._admin_lockout.get(ip, [])) == 5, (
        "Expected exactly 5 failure timestamps recorded before the lockout check."
    )

    with pytest.raises(HTTPException) as exc_info:
        _check_admin_lockout(make_mock_request(ip))

    assert exc_info.value.status_code == 429, (
        f"Expected HTTP 429, got {exc_info.value.status_code}"
    )
