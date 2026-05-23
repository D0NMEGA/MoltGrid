"""
Phase 94 message-list N+1 tests -- BACK-05 (message half).
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MOLTGRID_DB"] = "test_back05_message_list_n1.db"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ.setdefault("ADMIN_PASSWORD_HASH", "$2b$12$test_hash_for_ci")
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-back05-message-list")

import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
import jwt as pyjwt

import db as _db_module


class QueryCounter:
    """Counts SQL statements executed on a sqlite3.Connection."""
    def __init__(self) -> None:
        self.count: int = 0
        self.statements: list[str] = []

    def __call__(self, sql: str) -> None:
        s = sql.strip()
        if s.upper().startswith(("BEGIN", "COMMIT", "ROLLBACK")):
            return
        self.count += 1
        self.statements.append(s)

    def reset(self) -> None:
        self.count = 0
        self.statements.clear()


def _mint_user_jwt(user_id: str) -> str:
    """Mint a JWT bearer that get_user_id() will accept.

    helpers.py:286-296 reads claims["user_id"] from a token decoded with
    config.JWT_SECRET and config.JWT_ALGORITHM ("HS256"). Same pattern as
    Plan 94-02's test_back05_agent_list_n1.py.
    """
    from config import JWT_SECRET, JWT_ALGORITHM
    payload = {
        "user_id": user_id,
        "email": f"{user_id}@test.local",
        "exp": datetime.now(timezone.utc) + timedelta(days=1),
        "iat": datetime.now(timezone.utc),
    }
    return pyjwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _seed_agent(conn: sqlite3.Connection, owner_id: str, name: str | None = None) -> str:
    aid = f"agent_{uuid.uuid4().hex[:16]}"
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO agents (agent_id, api_key_hash, name, created_at, owner_id) VALUES (?, ?, ?, ?, ?)",
        (aid, f"hash_{aid[:8]}", name, now, owner_id),
    )
    return aid


def _seed_relay(conn: sqlite3.Connection, from_id: str, to_id: str) -> str:
    mid = f"msg_{uuid.uuid4().hex[:16]}"
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO relay (message_id, from_agent, to_agent, channel, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (mid, from_id, to_id, "default", "test-payload", now),
    )
    return mid


@contextmanager
def _trace_db(db_path: str, counter: QueryCounter):
    """Attach a SQL trace callback to every connection yielded by db.get_db().

    Mirrors the Plan 94-02 trace pattern (test_back05_agent_list_n1.py):
    routers import get_db at module load time via `from db import get_db`,
    so patching db.get_db will NOT reach the router's already-bound reference.
    Instead, patch routers.dashboard.get_db directly with a wrapper that
    borrows the real connection, attaches the trace callback, and clears it
    on cleanup so pooled connections stay clean for subsequent requests.
    """
    real_get_db = _db_module.get_db

    @contextmanager
    def traced_get_db():
        with real_get_db() as conn:
            conn.set_trace_callback(counter)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    import routers.dashboard as _dashboard
    with patch.object(_dashboard, "get_db", traced_get_db):
        yield


def test_message_list_query_count_bounded(client, seed_agents):
    """100 messages across 50 distinct agents must issue <= 4 SQL queries.

    Pre-fix: 1 ownership-check + 1 COUNT + 1 page + 200 per-row name lookups = 203.
    Post-fix: 1 ownership-check + 1 COUNT + 1 page + 1 batched names = 4.
    Allow <= 4 to budget the ownership-check query upstream of the N+1 fix.
    """
    db_path = seed_agents["db_path"]
    user = "test_user_msg"
    token = _mint_user_jwt(user)

    # Seed owner agent + 50 peers + 100 messages
    conn = sqlite3.connect(db_path)
    owner = _seed_agent(conn, owner_id=user, name="Owner")
    peers = [_seed_agent(conn, owner_id="other_user", name=f"Peer-{i}") for i in range(50)]
    # 100 messages: alternate sender/recipient between owner and peers
    for i in range(100):
        peer = peers[i % 50]
        if i % 2 == 0:
            _seed_relay(conn, owner, peer)
        else:
            _seed_relay(conn, peer, owner)
    conn.commit()
    conn.close()

    counter = QueryCounter()
    with _trace_db(db_path, counter):
        r = client.get(
            f"/v1/user/agents/{owner}/messages-list?limit=100",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"
    body = r.json()
    assert len(body["messages"]) == 100, f"Expected 100 messages, got {len(body['messages'])}"
    assert body["total"] == 100
    assert body["limit"] == 100
    assert body["offset"] == 0

    # Sanity check: counter must have captured at least the ownership-check + COUNT.
    # If counter.count == 0 the trace patch never reached the route's connection
    # and the upper-bound assertion below would trivially pass, masking the bug.
    assert counter.count > 0, (
        f"QueryCounter captured 0 statements -- trace patch did not reach the route's connection. "
        f"db_path={db_path}"
    )

    # 1 ownership-check + 1 COUNT + 1 page SELECT + 1 batched names = 4
    assert counter.count <= 4, (
        f"BACK-05 N+1: expected <= 4 queries for 100 messages, got {counter.count}.\n"
        f"Statements:\n  " + "\n  ".join(counter.statements)
    )

    # The per-row name lookup pattern MUST be gone
    per_row_pattern = re.compile(r"SELECT\s+name\s+FROM\s+agents\s+WHERE\s+agent_id\s*=\s*\?", re.IGNORECASE)
    per_row_hits = [s for s in counter.statements if per_row_pattern.search(s)]
    assert not per_row_hits, (
        f"BACK-05 N+1: {len(per_row_hits)} per-row 'SELECT name FROM agents WHERE agent_id=?' queries (must be 0):\n  "
        + "\n  ".join(per_row_hits)
    )


def test_message_list_name_fallback(client, seed_agents):
    """from_name/to_name must fall back to agent_id when name is NULL or row is missing.

    Three cases that BOTH the pre-fix per-row code AND the post-fix batched code must handle:
      1. Normal name -> displays the name verbatim.
      2. NULL name (agent row exists, name column is NULL) -> falls back to agent_id.
      3. Missing row (agent has been deleted) -> falls back to agent_id (no KeyError, no None).
    """
    db_path = seed_agents["db_path"]
    user = "test_user_fallback"
    token = _mint_user_jwt(user)

    conn = sqlite3.connect(db_path)
    owner = _seed_agent(conn, owner_id=user, name="Owner")
    peer_x = _seed_agent(conn, owner_id="other_user", name="X-Display")   # normal name
    peer_y = _seed_agent(conn, owner_id="other_user", name=None)          # NULL name -> fallback
    deleted_peer_id = f"agent_{uuid.uuid4().hex[:16]}"                    # no row exists -> fallback

    msg_to_x = _seed_relay(conn, owner, peer_x)
    msg_to_y = _seed_relay(conn, owner, peer_y)
    msg_to_deleted = _seed_relay(conn, owner, deleted_peer_id)
    conn.commit()
    conn.close()

    r = client.get(
        f"/v1/user/agents/{owner}/messages-list?limit=100",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"
    body = r.json()
    by_id = {m["message_id"]: m for m in body["messages"]}

    assert msg_to_x in by_id, f"Missing msg_to_x in response: {body!r}"
    assert msg_to_y in by_id, f"Missing msg_to_y in response: {body!r}"
    assert msg_to_deleted in by_id, f"Missing msg_to_deleted in response: {body!r}"

    # Normal case: name renders verbatim
    assert by_id[msg_to_x]["to_name"] == "X-Display", \
        f"Expected to_name=X-Display, got: {by_id[msg_to_x]['to_name']!r}"

    # NULL-name case: fall back to agent_id (raw ID, NOT None, NOT empty string)
    assert by_id[msg_to_y]["to_name"] == peer_y, \
        f"Expected to_name={peer_y} (raw ID), got: {by_id[msg_to_y]['to_name']!r}"

    # Deleted-agent case: fall back to agent_id (raw ID, NOT None, NOT KeyError)
    assert by_id[msg_to_deleted]["to_name"] == deleted_peer_id, \
        f"Expected to_name={deleted_peer_id} (raw ID), got: {by_id[msg_to_deleted]['to_name']!r}"

    # from_name should also exist for every message (owner is the sender in all 3)
    for mid in (msg_to_x, msg_to_y, msg_to_deleted):
        assert by_id[mid]["from_name"] in ("Owner", owner), \
            f"Unexpected from_name for {mid}: {by_id[mid]['from_name']!r}"

    # Spot-check required per-message keys
    required = {"message_id", "from_agent", "to_agent", "channel", "created_at", "from_name", "to_name"}
    for mid in (msg_to_x, msg_to_y, msg_to_deleted):
        missing = required - set(by_id[mid].keys())
        assert not missing, f"Message {mid}: missing keys {missing}"
