"""Password, token, and role primitives used by the API authentication layer.

Passwords are hashed with PBKDF2-SHA256 (stdlib only) using a per-user random
salt. Tokens are opaque, database-backed sessions so they can be revoked and do
not leak the password hashing parameters.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import binascii
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

_ALGORITHM = "HS256"
_ITERATIONS = 260_000
_SALT_BYTES = 16
_TOKEN_TTL_DAYS = 7
INVITATION_TTL_DAYS = 7
PASSWORD_RESET_TTL_DAYS = 1

# A session that authenticates no request for this long stops working even
# though its absolute expiry has not arrived. The 7-day token lifetime still
# bounds a session that is used continuously.
SESSION_IDLE_SECONDS = 30 * 60

# An authenticated GET refreshes the idle clock at most this often, so a
# steady stream of reads does not write to the auth database every time.
SESSION_TOUCH_SECONDS = 60

# Unified listing caps. A page is at most MAX_PAGE_SIZE rows; callers that do
# not ask for a size get DEFAULT_PAGE_SIZE.
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500

# Password length policy for every path that sets a password. The minimum keeps
# trivially guessable credentials out of the database; the maximum bounds the
# PBKDF2 work spent on caller-supplied input. Sign-in deliberately does not
# enforce this, so accounts that predate the policy keep working.
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
_ROLE_ADMIN = "admin"
_ROLE_OPERATOR = "operator"
_ROLE_VIEWER = "viewer"
_ALL_ROLES = (_ROLE_ADMIN, _ROLE_OPERATOR, _ROLE_VIEWER)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _ITERATIONS
    )
    return f"pbkdf2${_ITERATIONS}${base64.urlsafe_b64encode(salt).decode('ascii')}${base64.urlsafe_b64encode(derived).decode('ascii')}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt_b64, derived_b64 = stored.split("$")
        if algorithm != "pbkdf2":
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(derived_b64.encode("ascii"))
        derived = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(iterations)
        )
        return hmac.compare_digest(derived, expected)
    except (ValueError, TypeError, binascii.Error):
        return False


# Verification target for addresses that do not exist. Sign-in runs a real
# PBKDF2 verification against this value even when no account matched, so the
# response time does not reveal whether an email address is registered. The
# salt and derived key are random and discarded; no password matches them.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


def password_policy_error(password: str) -> str | None:
    """Return why ``password`` may not be stored, or ``None`` when it may."""
    if not password.strip():
        return "password must contain at least one non-whitespace character"
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"password must be at least {MIN_PASSWORD_LENGTH} characters"
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"password must be at most {MAX_PASSWORD_LENGTH} characters"
    return None


def new_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    """Stable digest used to store single-use links without the raw token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def canonical_email(email: str) -> str:
    """Return the stored and compared form of an email address.

    Addresses are compared case-insensitively with surrounding whitespace
    ignored. Every write goes through this function, so a differently-cased
    spelling cannot create a second account for the same person.
    """
    return email.strip().lower()


def new_salt() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(_SALT_BYTES)).decode("ascii")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def expires_at(now: str | None = None, days: int = _TOKEN_TTL_DAYS) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def idle_cutoff(now: str | None = None, seconds: int = SESSION_IDLE_SECONDS) -> str:
    """Return the oldest ``last_seen_at`` a session may still have."""
    current = (
        datetime.fromisoformat(now.replace("Z", "+00:00"))
        if now is not None
        else datetime.now(timezone.utc)
    )
    return (current - timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def is_admin_role(role: str) -> bool:
    return role == _ROLE_ADMIN


def is_operator_role(role: str) -> bool:
    return role in (_ROLE_ADMIN, _ROLE_OPERATOR)


def all_roles() -> tuple[str, ...]:
    return _ALL_ROLES
