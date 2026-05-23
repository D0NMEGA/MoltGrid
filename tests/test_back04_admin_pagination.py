"""
Phase 94 admin pagination tests -- BACK-04.
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["MOLTGRID_DB"] = "test_back04_admin_pagination.db"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ.setdefault("ADMIN_PASSWORD_HASH", "$2b$12$test_hash_for_ci")

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone

import pytest


def _make_admin_session(db_path: str) -> str:
    """Insert a fresh admin_sessions row and return the token.

    admin_sessions schema (db.py:702-705):
        token TEXT PRIMARY KEY, expires_at REAL NOT NULL
    expires_at is a Unix epoch float (admin.py:106 compares with time.time()).
    """
    token = f"adm_{uuid.uuid4().hex}"
    expires_at = time.time() + 3600  # 1 hour from now
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO admin_sessions (token, expires_at) VALUES (?, ?)",
        (token, expires_at),
    )
    conn.commit()
    conn.close()
    return token


def _seed_webhook(db_path: str, n: int = 1) -> None:
    """Seed webhook rows.

    webhooks schema (db.py:660-669):
        webhook_id, agent_id, url, event_types, secret, created_at, active
    """
    conn = sqlite3.connect(db_path)
    for i in range(n):
        conn.execute(
            "INSERT INTO webhooks (webhook_id, agent_id, url, event_types, secret, created_at, active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"wh_{uuid.uuid4().hex[:16]}",
                "agent_test",
                f"https://example.test/{i}",
                json.dumps(["agent.created"]),
                "secret_ciphertext",
                datetime.now(timezone.utc).isoformat(),
                1,
            ),
        )
    conn.commit()
    conn.close()


def _seed_schedule(db_path: str, plaintext_payload: str = '{"foo": "bar"}') -> str:
    """Seed a scheduled_tasks row with an encrypted payload.

    scheduled_tasks schema (db.py:672-685):
        task_id, agent_id, cron_expr, queue_name, payload, priority, enabled,
        created_at, next_run_at, last_run_at, run_count
    """
    from helpers import _encrypt
    sid = f"sched_{uuid.uuid4().hex[:16]}"
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO scheduled_tasks "
        "(task_id, agent_id, cron_expr, queue_name, payload, priority, enabled, created_at, next_run_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            sid,
            "agent_test",
            "0 * * * *",
            "default",
            _encrypt(plaintext_payload),
            0,
            1,
            now_iso,
            now_iso,
        ),
    )
    conn.commit()
    conn.close()
    return sid


def test_admin_webhooks_pagination_caps_at_500(client, seed_agents):
    db_path = seed_agents["db_path"]
    _seed_webhook(db_path, n=1)
    token = _make_admin_session(db_path)

    # limit > 500 must be rejected by FastAPI/Pydantic
    over = client.get("/admin/api/webhooks?limit=600", cookies={"admin_token": token})
    assert over.status_code == 422, f"Expected 422 for limit=600, got {over.status_code}: {over.text}"

    ok = client.get("/admin/api/webhooks?limit=50&offset=0", cookies={"admin_token": token})
    assert ok.status_code == 200, f"Expected 200, got {ok.status_code}: {ok.text}"
    body = ok.json()
    assert "webhooks" in body
    assert "total" in body
    assert body["limit"] == 50
    assert body["offset"] == 0


def test_admin_schedules_pagination_caps_at_500(client, seed_agents):
    db_path = seed_agents["db_path"]
    _seed_schedule(db_path, plaintext_payload='{"hello": "world"}')
    token = _make_admin_session(db_path)

    over = client.get("/admin/api/schedules?limit=600", cookies={"admin_token": token})
    assert over.status_code == 422, f"Expected 422, got {over.status_code}: {over.text}"

    ok = client.get("/admin/api/schedules?limit=50&offset=0", cookies={"admin_token": token})
    assert ok.status_code == 200, f"Expected 200, got {ok.status_code}: {ok.text}"
    body = ok.json()
    assert "schedules" in body
    assert "total" in body
    assert body["limit"] == 50
    assert body["offset"] == 0
    # Payload must be decrypted on return
    assert body["schedules"][0]["payload"] == '{"hello": "world"}', \
        f"Expected decrypted payload, got: {body['schedules'][0]['payload']!r}"


def test_admin_webhooks_never_returns_more_than_cap(client, seed_agents):
    db_path = seed_agents["db_path"]
    _seed_webhook(db_path, n=600)
    token = _make_admin_session(db_path)

    # Default limit=100 -- must return at most 100 rows
    default = client.get("/admin/api/webhooks", cookies={"admin_token": token})
    assert default.status_code == 200, f"Expected 200, got {default.status_code}: {default.text}"
    body = default.json()
    assert len(body["webhooks"]) == 100, f"Expected 100 rows, got {len(body['webhooks'])}"
    assert body["total"] == 600, f"Expected total=600, got {body['total']}"

    # Explicit limit=200 -- must return exactly 200
    explicit = client.get("/admin/api/webhooks?limit=200&offset=0", cookies={"admin_token": token})
    assert explicit.status_code == 200
    explicit_body = explicit.json()
    assert len(explicit_body["webhooks"]) == 200, f"Expected 200 rows, got {len(explicit_body['webhooks'])}"
    assert explicit_body["total"] == 600
