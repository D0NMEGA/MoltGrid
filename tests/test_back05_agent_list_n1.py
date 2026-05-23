"""
Phase 94 agent-list N+1 tests -- BACK-05 (agent half).
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MOLTGRID_DB"] = "test_back05_agent_list_n1.db"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ.setdefault("ADMIN_PASSWORD_HASH", "$2b$12$test_hash_for_ci")
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-back05-agent-list")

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
    config.JWT_SECRET and config.JWT_ALGORITHM ("HS256").
    """
    from config import JWT_SECRET, JWT_ALGORITHM
    payload = {
        "user_id": user_id,
        "email": f"{user_id}@test.local",
        "exp": datetime.now(timezone.utc) + timedelta(days=1),
        "iat": datetime.now(timezone.utc),
    }
    return pyjwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _seed_agents_bulk(db_path: str, owner_id: str, n: int) -> list:
    conn = sqlite3.connect(db_path)
    now = datetime.now(timezone.utc).isoformat()
    ids = []
    for i in range(n):
        aid = f"agent_{uuid.uuid4().hex[:16]}"
        ids.append(aid)
        conn.execute(
            "INSERT INTO agents (agent_id, api_key_hash, name, created_at, owner_id) VALUES (?,?,?,?,?)",
            (aid, f"hash_{i}", f"BulkAgent-{i}", now, owner_id),
        )
    conn.commit()
    conn.close()
    return ids


def _seed_progress_agents(db_path: str, owner_id: str) -> dict:
    """Seed 3 agents covering distinct onboarding-progress branches."""
    conn = sqlite3.connect(db_path)
    now = datetime.now(timezone.utc).isoformat()
    a = f"agent_a_{uuid.uuid4().hex[:8]}"
    b = f"agent_b_{uuid.uuid4().hex[:8]}"
    c = f"agent_c_{uuid.uuid4().hex[:8]}"

    # Agent A: bare -- progress should be 1 (registration only)
    conn.execute(
        "INSERT INTO agents (agent_id, api_key_hash, name, description, heartbeat_at, request_count, created_at, owner_id) "
        "VALUES (?, ?, ?, NULL, NULL, 0, ?, ?)",
        (a, "h_a", "AgentA", now, owner_id),
    )

    # Agent B: description + heartbeat + memory + messages_sent -- progress 5
    conn.execute(
        "INSERT INTO agents (agent_id, api_key_hash, name, description, heartbeat_at, request_count, created_at, owner_id) "
        "VALUES (?, ?, ?, 'has desc', ?, 0, ?, ?)",
        (b, "h_b", "AgentB", now, now, owner_id),
    )
    conn.execute(
        "INSERT INTO memory (agent_id, key, value, namespace, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (b, "k1", "v1", "default", now, now),
    )
    conn.execute(
        "INSERT INTO relay (message_id, from_agent, to_agent, channel, payload, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (f"msg_{uuid.uuid4().hex[:12]}", b, a, "default", "p", now),
    )

    # Agent C: description + heartbeat + queue + scheduled_tasks -- progress 5
    conn.execute(
        "INSERT INTO agents (agent_id, api_key_hash, name, description, heartbeat_at, request_count, created_at, owner_id) "
        "VALUES (?, ?, ?, 'has desc', ?, 0, ?, ?)",
        (c, "h_c", "AgentC", now, now, owner_id),
    )
    conn.execute(
        "INSERT INTO queue (job_id, agent_id, queue_name, payload, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (f"job_{uuid.uuid4().hex[:12]}", c, "default", "p", "queued", now),
    )
    conn.execute(
        "INSERT INTO scheduled_tasks (task_id, agent_id, cron_expr, queue_name, payload, enabled, next_run_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (f"sched_{uuid.uuid4().hex[:12]}", c, "0 * * * *", "default", "p", 1, now, now),
    )

    conn.commit()
    conn.close()
    return {"a": a, "b": b, "c": c}


@contextmanager
def _trace_db(db_path: str, counter: QueryCounter):
    """Attach a SQL trace callback to every connection yielded by db.get_db().

    The conftest `client` fixture patches `_sqlite_pool` to None at the moment
    TestClient is constructed, but FastAPI lifespan startup calls init_sqlite_pool()
    which re-creates the pool from 5 pre-existing sqlite3.Connection objects --
    so wrapping sqlite3.connect alone is too late. Instead, we wrap get_db()
    itself: borrow the real connection via the original generator, attach the
    callback before yielding to the caller, detach on cleanup so the pooled
    connection is clean for the next user.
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

    # Patch every router's already-imported reference to get_db. Routers do
    # `from db import get_db` at import time, so we must patch each module's
    # binding, not just `db.get_db`.
    import routers.dashboard as _dashboard
    with patch.object(_dashboard, "get_db", traced_get_db):
        yield


def test_agent_list_empty_returns_empty(client, seed_agents):
    """Empty agent list MUST NOT crash on IN () -- guards Pitfall 4."""
    user = "test_user_empty"
    token = _mint_user_jwt(user)
    r = client.get("/v1/user/agents", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"
    body = r.json()
    assert body == {"agents": [], "count": 0}, f"Expected empty list, got: {body!r}"


def test_agent_list_query_count_bounded(client, seed_agents):
    """200 agents must issue <= 5 SQL queries (1 outer + 3 batched IN + 1 buffer)."""
    db_path = seed_agents["db_path"]
    user = "test_user_bulk"
    _seed_agents_bulk(db_path, user, n=200)
    token = _mint_user_jwt(user)

    counter = QueryCounter()
    with _trace_db(db_path, counter):
        r = client.get("/v1/user/agents", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"
    body = r.json()
    assert len(body["agents"]) == 200, f"Expected 200 agents, got {len(body['agents'])}"
    assert body["count"] == 200

    # Sanity check: the counter must have captured at least the outer SELECT.
    # If counter.count == 0 then the trace patch never reached the connection
    # the route used -- assertion below would trivially pass and mask the bug.
    assert counter.count > 0, (
        f"QueryCounter captured 0 statements -- trace patch did not reach the route's connection. "
        f"db_path={db_path}"
    )

    assert counter.count <= 5, (
        f"BACK-05 N+1: expected <= 5 queries for 200 agents, got {counter.count}.\n"
        f"Statements:\n  " + "\n  ".join(counter.statements)
    )

    per_row_pattern = re.compile(r"WHERE\s+agent_id\s*=\s*\?", re.IGNORECASE)
    per_row_hits = [s for s in counter.statements if per_row_pattern.search(s)]
    assert not per_row_hits, (
        f"BACK-05 N+1: {len(per_row_hits)} per-row WHERE agent_id=? queries (must be 0):\n  "
        + "\n  ".join(per_row_hits)
    )


def test_agent_list_onboarding_progress_snapshot(client, seed_agents):
    """onboarding_progress must be byte-identical to pre-refactor formula."""
    db_path = seed_agents["db_path"]
    user = "test_user_progress"
    ids = _seed_progress_agents(db_path, user)
    token = _mint_user_jwt(user)

    r = client.get("/v1/user/agents", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text}"
    body = r.json()
    by_id = {a["agent_id"]: a for a in body["agents"]}

    assert by_id[ids["a"]]["onboarding_progress"] == 1, \
        f"Agent A: expected 1, got {by_id[ids['a']]['onboarding_progress']}"
    assert by_id[ids["b"]]["onboarding_progress"] == 5, \
        f"Agent B: expected 5, got {by_id[ids['b']]['onboarding_progress']}"
    assert by_id[ids["c"]]["onboarding_progress"] == 5, \
        f"Agent C: expected 5, got {by_id[ids['c']]['onboarding_progress']}"

    required_keys = {"agent_id", "name", "messages_sent", "messages_received", "memory_keys",
                     "credits_balance", "messages_count", "capabilities", "skills",
                     "onboarding_progress", "onboarding_completed"}
    for label in ("a", "b", "c"):
        missing = required_keys - set(by_id[ids[label]].keys())
        assert not missing, f"Agent {label}: missing keys {missing}"
