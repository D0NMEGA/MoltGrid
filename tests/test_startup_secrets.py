"""
Phase 93 startup secret validation tests -- BACK-06.
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest


def test_startup_fails_missing_jwt_secret(monkeypatch):
    """_validate_required_secrets raises RuntimeError when JWT_SECRET is missing in non-test env.

    Production is simulated by clearing PYTEST_CURRENT_TEST and ensuring
    MOLTGRID_ENV is not "test" -- this matches the explicit-flag detection in
    _validate_required_secrets (the old spoofable MOLTGRID_DB substring check
    was removed).
    """
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MOLTGRID_ENV", raising=False)
    from config import _validate_required_secrets
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        _validate_required_secrets()


def test_startup_fails_missing_stripe_webhook_secret(monkeypatch):
    """_validate_required_secrets raises RuntimeError when STRIPE_SECRET_KEY is set but STRIPE_WEBHOOK_SECRET is unset.

    Production is simulated by clearing PYTEST_CURRENT_TEST and MOLTGRID_ENV.
    """
    monkeypatch.setenv("JWT_SECRET", "x" * 64)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MOLTGRID_ENV", raising=False)
    from config import _validate_required_secrets
    with pytest.raises(RuntimeError, match="STRIPE_WEBHOOK_SECRET"):
        _validate_required_secrets()


def test_startup_passes_with_secrets(monkeypatch):
    """_validate_required_secrets returns None when both required secrets are present.

    Production is simulated (PYTEST_CURRENT_TEST and MOLTGRID_ENV cleared) so
    the validator actually runs its checks rather than short-circuiting.
    """
    monkeypatch.setenv("JWT_SECRET", "x" * 64)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_x")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MOLTGRID_ENV", raising=False)
    from config import _validate_required_secrets
    result = _validate_required_secrets()
    assert result is None


def test_startup_skipped_under_pytest_marker(monkeypatch):
    """_validate_required_secrets returns without raising when PYTEST_CURRENT_TEST is set."""
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_startup_secrets.py::dummy")
    from config import _validate_required_secrets
    # Should not raise even though JWT_SECRET is missing
    result = _validate_required_secrets()
    assert result is None


def test_startup_no_stripe_no_failure(monkeypatch):
    """_validate_required_secrets does not raise when Stripe is not configured at all.

    Production is simulated (PYTEST_CURRENT_TEST and MOLTGRID_ENV cleared).
    """
    monkeypatch.setenv("JWT_SECRET", "x" * 64)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("MOLTGRID_ENV", raising=False)
    from config import _validate_required_secrets
    result = _validate_required_secrets()
    assert result is None


def test_webhook_rejects_unsigned_when_stripe_configured(monkeypatch):
    """An unsigned webhook is rejected with 500 when Stripe is configured but the webhook secret is missing."""
    monkeypatch.setenv("MOLTGRID_DB", "test_startup_secrets.db")
    # billing.py imported STRIPE_SECRET_KEY / STRIPE_WEBHOOK_SECRET from config into
    # its own module namespace -- the handler reads routers.billing.STRIPE_SECRET_KEY,
    # so only that module-level binding needs patching (patching config is redundant).
    import routers.billing as _billing
    monkeypatch.setattr(_billing, "STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setattr(_billing, "STRIPE_WEBHOOK_SECRET", "")
    from fastapi.testclient import TestClient
    from main import app
    with TestClient(app, raise_server_exceptions=False) as c:
        resp = c.post("/v1/stripe/webhook", content=b'{"type":"checkout.session.completed"}',
                      headers={"stripe-signature": ""})
    assert resp.status_code == 500
    assert "Webhook secret not configured" in resp.text
