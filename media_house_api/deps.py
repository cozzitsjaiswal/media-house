"""Dependency injection helpers for the API.

These resolve the store, auth store, and the authenticated current user from the
request instead of threading them through every endpoint.
"""

from __future__ import annotations

from typing import Annotated, Callable

from fastapi import Depends, Header, Request, status
from fastapi import HTTPException as FastAPIHTTPException

from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore

from .config import Settings
from .db import AuthStore
from .exceptions import forbidden, not_found, unauthorized
from .jobs import JobStore
from .net import IPNetwork
from .security import idle_cutoff, is_operator_role, now_iso
from .throttle import LoginThrottle


def get_store(request: Request) -> MediaHouseStore:
    return request.app.state.store


def get_auth(request: Request) -> AuthStore:
    return request.app.state.auth


def get_jobs(request: Request) -> JobStore:
    return request.app.state.jobs


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_login_email_throttle(request: Request) -> LoginThrottle:
    return request.app.state.login_email_throttle


def get_login_ip_throttle(request: Request) -> LoginThrottle:
    return request.app.state.login_ip_throttle


def get_trusted_proxies(request: Request) -> tuple[IPNetwork, ...]:
    return request.app.state.trusted_proxies


def get_token(request: Request) -> str | None:
    authorization = request.headers.get("Authorization")
    if authorization is None or not authorization.startswith("Bearer "):
        return None
    return authorization.split(" ", 1)[1].strip()


def get_current_user(request: Request) -> dict:
    token = get_token(request)
    if token is None:
        raise unauthorized("missing_or_invalid_token", "Authorization: Bearer <token> is required")
    auth = get_auth(request)
    session = auth.get_session_by_token(token)
    now = now_iso()
    # ``<=``: a session whose expiry second has arrived is over, matching the
    # listing query and the startup sweep that deletes expired rows.
    if session is None or session["expires_at"] <= now:
        raise unauthorized("missing_or_invalid_token", "Token missing, expired, or revoked")
    # A session idle past the window is over too. Deleting it keeps the
    # listing honest and stops a token from waiting out the window and then
    # coming back to life. A NULL ``last_seen_at`` cannot occur in a migrated
    # file, and is treated as expired if one appears.
    last_seen = session["last_seen_at"]
    if last_seen is None or last_seen <= idle_cutoff(now):
        auth.delete_session(session["id"])
        raise unauthorized("missing_or_invalid_token", "Token missing, expired, or revoked")
    user = auth.get_user(session["user_id"])
    if user is None or user.get("deactivated_at"):
        # A deactivated account is reported exactly like a revoked token;
        # its sessions were deleted when it was disabled, so this is only a
        # guard against a row that survived the revocation.
        raise unauthorized("missing_or_invalid_token", "Token missing, expired, or revoked")
    auth.touch_session(session["id"], now)
    return user


def role_required(*allowed: str) -> Callable:
    def enforce(current_user: dict = Depends(get_current_user)) -> dict:
        if current_user["role"] not in allowed:
            raise forbidden(
                "insufficient_role",
                f"Role {current_user['role']!r} is not allowed for this action",
            )
        return current_user

    return enforce


def operator_only() -> Callable:
    return role_required("operator", "admin")


def admin_only() -> Callable:
    return role_required("admin")


def viewer_or_above() -> Callable:
    return role_required("viewer", "operator", "admin")


def company_scope(current_user: dict) -> int | None:
    """Return the caller's tenant scope for company-owned records.

    A user assigned to a company is always restricted to that company. An
    administrator with no company assignment owns the whole install and keeps
    the unscoped view; any other caller without a company is rejected instead
    of silently receiving a global read.
    """
    scope = current_user.get("company_id")
    if scope is None and current_user.get("role") != "admin":
        raise forbidden("cross_tenant_scope", "this endpoint requires a company scope")
    return scope


def scoped_get_or_404(
    fetch: Callable[..., dict],
    object_id: int,
    current_user: dict,
    *,
    code: str,
    message: str,
) -> dict:
    """Fetch one company-scoped row, turning a miss into a 404 for that resource.

    Another tenant's row is indistinguishable from a missing one, so a client
    cannot enumerate ids it is not a member of.
    """
    try:
        return fetch(object_id, company_id=company_scope(current_user))
    except NotFoundError:
        raise not_found(code, message) from None


def prospect_or_404(prospect_id: int, current_user: dict, store: MediaHouseStore) -> dict:
    """Return a prospect only when the caller's company owns it (404 otherwise)."""
    return scoped_get_or_404(
        store.get_prospect,
        prospect_id,
        current_user,
        code="prospect_not_found",
        message="prospect not found",
    )
