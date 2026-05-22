"""
MoltGrid Configuration — all constants and environment variable loading.
Extracted from main.py to serve as the shared config module for router modules.
"""

import os
import secrets
import logging

from cryptography.fernet import Fernet

logger = logging.getLogger("moltgrid")

# ─── Config ───────────────────────────────────────────────────────────────────
MAX_MEMORY_VALUE_SIZE = 50_000  # 50KB per value
MAX_QUEUE_PAYLOAD_SIZE = 100_000  # 100KB per job
RATE_LIMIT_WINDOW = 60  # seconds -- retained for X-RateLimit-Reset header calculation
DEFAULT_RATE_LIMIT_MAX = 120  # unauthenticated/fallback value for X-RateLimit-Limit header
TIER_RATE_LIMITS = {
    "free":  120,
    "hobby": 300,
    "team":  600,
    "scale": 1200,
}

# Per-endpoint base limits (free tier) -- scaled by TIER_MULTIPLIERS for paid tiers
TIER_ENDPOINT_LIMITS = {
    "auth_login": "20/minute",
    "auth_signup": "3/hour",       # See TIER_AUTH_SIGNUP_LIMITS for per-tier overrides
    "auth_forgot": "5/hour",
    "auth_2fa_reset": "3/hour",
    "agent_read": "120/minute",
    "agent_write": "60/minute",
    "admin": "60/minute",       # fixed, not tier-scaled
    "billing": "30/minute",     # fixed, not tier-scaled
}
TIER_MULTIPLIERS = {"free": 1, "hobby": 2.5, "team": 5, "scale": 10}
FIXED_CATEGORIES = {"admin", "billing"}  # Only admin and billing are fixed

# auth_signup rate limits -- generous for authenticated users since max_agents
# enforcement is the real guard. Unauthenticated (free fallback) gets a tighter
# IP-based limit to prevent orphan-agent spam.
TIER_AUTH_SIGNUP_LIMITS = {
    "free": "10/hour",
    "hobby": "30/hour",
    "team": "100/hour",
    "scale": "500/hour",
}

# Subscription tier limits
TIER_LIMITS = {
    "free":  {"max_agents": 1,   "max_api_calls": 10_000},
    "hobby": {"max_agents": 10,  "max_api_calls": 1_000_000},
    "team":  {"max_agents": 50,  "max_api_calls": 10_000_000},
    "scale": {"max_agents": 200, "max_api_calls": None},  # unlimited
}

# Admin auth: load password hash from env (set on VPS only, never in code)
ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "")
ADMIN_SESSION_TTL = 3600 * 24  # 24 hours

# Encrypted storage: set ENCRYPTION_KEY env var to enable AES encryption at rest
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY", "")
_fernet = Fernet(ENCRYPTION_KEY.encode()) if ENCRYPTION_KEY else None

# JWT auth for user accounts.
# The ephemeral fallback is gated to test environments only: in production a
# missing JWT_SECRET must surface as a hard startup failure via
# _validate_required_secrets(), NOT as a silent per-worker random key (which
# would make the four Uvicorn workers unable to verify each other's tokens).
JWT_SECRET = os.getenv("JWT_SECRET", "")
if not JWT_SECRET:
    _jwt_secret_is_test_env = (
        bool(os.getenv("PYTEST_CURRENT_TEST"))
        or os.getenv("MOLTGRID_ENV", "").lower() == "test"
    )
    if _jwt_secret_is_test_env:
        JWT_SECRET = secrets.token_hex(32)
        logger.warning("JWT_SECRET not set — using ephemeral key (test environment only)")
    # else: leave JWT_SECRET empty -- _validate_required_secrets() raises at startup

# MoltBook service-to-service auth
MOLTBOOK_SERVICE_KEY = os.getenv("MOLTBOOK_SERVICE_KEY", "")
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_DAYS = 7

# Stripe billing
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_HOBBY = os.getenv("STRIPE_PRICE_HOBBY", "")
STRIPE_PRICE_TEAM = os.getenv("STRIPE_PRICE_TEAM", "")
STRIPE_PRICE_SCALE = os.getenv("STRIPE_PRICE_SCALE", "")

import stripe as _stripe_module
if STRIPE_SECRET_KEY:
    _stripe_module.api_key = STRIPE_SECRET_KEY

STRIPE_TIER_PRICES = {
    "hobby": STRIPE_PRICE_HOBBY,
    "team":  STRIPE_PRICE_TEAM,
    "scale": STRIPE_PRICE_SCALE,
}

# SMTP config
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.hostinger.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_FROM = os.getenv("SMTP_FROM", "noreply@moltgrid.net")
SMTP_USER = os.getenv("SMTP_USER", os.getenv("SMTP_FROM", "noreply@moltgrid.net"))  # login username (Gmail address)
SMTP_TO = os.getenv("SMTP_TO", "contact@moltgrid.net")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")

if not SMTP_FROM or not SMTP_TO or not SMTP_PASSWORD:
    logger.warning("SMTP environment variables not set — contact form will be disabled.")

# Google OAuth
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI = os.getenv("GOOGLE_REDIRECT_URI", "https://api.moltgrid.net/v1/auth/google/callback")

# Cloudflare Turnstile CAPTCHA
TURNSTILE_SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "")

# Redis (shared cache + rate limit storage for multi-worker)
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
REDIS_KEY_PREFIX = "moltgrid:"

# asyncpg pool configuration (native async PostgreSQL)
ASYNCPG_MIN_SIZE = int(os.getenv("ASYNCPG_MIN_SIZE", "5"))
ASYNCPG_MAX_SIZE = int(os.getenv("ASYNCPG_MAX_SIZE", "20"))
ASYNCPG_COMMAND_TIMEOUT = int(os.getenv("ASYNCPG_COMMAND_TIMEOUT", "30"))

# IP-based auth rate limiting (brute-force protection)
AUTH_RATE_LIMIT_MAX = 10      # max attempts per window
AUTH_RATE_LIMIT_WINDOW = 300  # 5-minute window (seconds)


def _validate_required_secrets() -> None:
    """Fail hard at startup if critical secrets are missing in production.

    Called from the main.py lifespan hook (after the event loop starts, before
    requests are served). Skipped automatically when running under pytest
    (PYTEST_CURRENT_TEST) or when MOLTGRID_ENV is explicitly set to "test", so
    CI and local test runs are not blocked. The previous MOLTGRID_DB substring
    check was removed -- it was spoofable: any production database path
    containing the substring "test" (e.g. latest.db, db-test1) silently
    disabled validation.
    """
    is_test = (
        bool(os.getenv("PYTEST_CURRENT_TEST"))
        or os.getenv("MOLTGRID_ENV", "").lower() == "test"
    )
    if is_test:
        return
    errors = []
    if not os.getenv("JWT_SECRET"):
        errors.append("JWT_SECRET not set -- multi-worker token verification will fail (each worker mints its own ephemeral key)")
    if os.getenv("STRIPE_SECRET_KEY") and not os.getenv("STRIPE_WEBHOOK_SECRET"):
        errors.append("STRIPE_WEBHOOK_SECRET not set -- Stripe webhook events would bypass signature verification")
    if errors:
        raise RuntimeError(
            "STARTUP FAILURE -- missing required secrets:\n"
            + "\n".join(f"  - {e}" for e in errors)
        )
