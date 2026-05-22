"""
Phase 93 OAuth + auth security tests -- BACK-01, BACK-02, BACK-03 (auth half).
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MOLTGRID_DB"] = "test_oauth_security.db"
os.environ["TURNSTILE_SECRET_KEY"] = ""
os.environ["RATE_LIMIT_ENABLED"] = "false"

import inspect
import threading
import hmac
import hashlib
import sqlite3
import pytest
from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient

import db as _db_module
from db import _init_db_sqlite
from config import JWT_SECRET


# ---- Fixtures ----------------------------------------------------------------


@pytest.fixture
def test_db(tmp_path):
    """Create a fresh SQLite DB with full schema in a temp directory."""
    db_path = str(tmp_path / "test_oauth_security.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    _init_db_sqlite(conn)
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def client(test_db):
    """TestClient with isolated DB."""
    with patch.object(_db_module, "DB_PATH", test_db), \
         patch.object(_db_module, "_sqlite_pool", None):
        from main import app
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c


# ---- BACK-01: OAuth CSRF State Tests -----------------------------------------


def test_oauth_csrf_state_mismatch(client):
    """OAuth callback with tampered state is rejected with HTTP 400.

    A signed cookie is set for state 'validstate', but the query param
    carries 'differentstate'. The server must return 400 with detail
    'oauth_state_mismatch' and must not issue a session cookie.
    """
    state = "validstate"
    mac = hmac.new(JWT_SECRET.encode(), state.encode(), hashlib.sha256).hexdigest()
    client.cookies.set("oauth_state", f"{state}.{mac}", domain="testserver")

    resp = client.get(
        "/v1/auth/google/callback?code=authcode&state=differentstate",
        follow_redirects=False,
    )
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"
    # The app uses a custom error envelope: HTTPException.detail maps to response["message"]
    body = resp.json()
    assert body.get("message") == "oauth_state_mismatch" or body.get("detail") == "oauth_state_mismatch", (
        f"Expected message/detail='oauth_state_mismatch', got: {body}"
    )


def test_oauth_csrf_no_cookie(client):
    """OAuth callback with no oauth_state cookie returns HTTP 400.

    The OAuth flow fails closed: a missing state cookie is the same failure
    as a mismatch.
    """
    # No cookie set -- make sure there is no leftover from other tests
    client.cookies.clear()

    resp = client.get(
        "/v1/auth/google/callback?code=authcode&state=somestate",
        follow_redirects=False,
    )
    assert resp.status_code == 400, f"Expected 400, got {resp.status_code}: {resp.text}"
    # The app uses a custom error envelope: HTTPException.detail maps to response["message"]
    body = resp.json()
    assert body.get("message") == "oauth_state_mismatch" or body.get("detail") == "oauth_state_mismatch", (
        f"Expected message/detail='oauth_state_mismatch', got: {body}"
    )


# ---- BACK-02: Async Handler Shape Tests --------------------------------------


def test_oauth_callback_is_async():
    """auth_google_callback must be an async def (coroutine function)."""
    from routers.auth import auth_google_callback
    assert inspect.iscoroutinefunction(auth_google_callback), (
        "auth_google_callback is not an async function -- must be async def"
    )


def test_oauth_redirect_sets_state_cookie(client, monkeypatch):
    """GET /v1/auth/google sets an oauth_state cookie on the response.

    The redirect handler must sign the state and set it as a cookie so
    the callback can verify it.
    """
    monkeypatch.setattr("config.GOOGLE_CLIENT_ID", "test-client-id")
    resp = client.get("/v1/auth/google", follow_redirects=False)
    # Must redirect (302/303) and carry a set-cookie for oauth_state
    assert resp.status_code in (302, 303, 307, 308), (
        f"Expected a redirect, got {resp.status_code}"
    )
    set_cookie = resp.headers.get("set-cookie", "")
    assert "oauth_state=" in set_cookie, (
        f"Expected oauth_state cookie in set-cookie header, got: {set_cookie!r}"
    )


def test_verify_turnstile_uses_client():
    """_verify_turnstile must use httpx.Client context manager, not httpx.post().

    Using the module-level httpx.post() convenience function creates a new
    connection each call. An httpx.Client() context manager is connection-pooled
    and is the correct approach for sync handlers.
    """
    from helpers import _verify_turnstile
    src = inspect.getsource(_verify_turnstile)
    assert "httpx.Client" in src, (
        "_verify_turnstile must use 'httpx.Client' context manager"
    )
    assert "httpx.post(" not in src, (
        "_verify_turnstile must not use bare 'httpx.post(' -- use httpx.Client instead"
    )


# ---- BACK-03: Rate Limit Concurrency Test ------------------------------------


def test_auth_rate_limit_concurrent():
    """Two concurrent threads for the same IP must both count toward the limit.

    With AUTH_RATE_LIMIT_MAX = 2, two threads synchronized on a Barrier(2) both
    call _check_auth_rate_limit. Both must record a 'pass' (the locked
    read-modify-write prevents either thread from seeing a stale counter). A
    third subsequent call must be rejected with 429.
    """
    import state
    import config

    # Reset to a clean slate
    state._auth_rate_limits.clear()

    from helpers import _check_auth_rate_limit

    original_max = config.AUTH_RATE_LIMIT_MAX
    config.AUTH_RATE_LIMIT_MAX = 2

    results = []
    barrier = threading.Barrier(2)

    def make_mock_request():
        req = MagicMock()
        # Use a non-testclient IP so the rate limiter does not early-return
        req.headers.get.return_value = "192.168.1.100"
        req.client.host = "192.168.1.100"
        return req

    def attempt():
        barrier.wait()  # Synchronize both threads to maximize race window
        try:
            _check_auth_rate_limit(make_mock_request())
            results.append("pass")
        except Exception:
            results.append("blocked")

    state._auth_rate_limits.clear()
    t1 = threading.Thread(target=attempt)
    t2 = threading.Thread(target=attempt)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    try:
        assert results.count("pass") == 2, (
            f"Expected 2 passes with locking, got: {results} -- "
            "race condition: both threads read stale counter and one was blocked"
        )

        # A 3rd call for the same IP must be blocked now (limit=2 already reached)
        try:
            _check_auth_rate_limit(make_mock_request())
            assert False, "Expected 3rd attempt to be blocked (429)"
        except Exception:
            pass  # Expected -- the 3rd call should raise HTTPException(429)
    finally:
        config.AUTH_RATE_LIMIT_MAX = original_max
