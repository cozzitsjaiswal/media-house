"""Authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore

from ..config import Settings
from ..db import AuthStore
from ..deps import (
    admin_only,
    company_scope,
    get_auth,
    get_current_user,
    get_login_email_throttle,
    get_login_ip_throttle,
    get_store,
    get_trusted_proxies,
)
from ..exceptions import (
    bad_request,
    conflict,
    forbidden,
    not_found,
    too_many_requests,
    unauthorized,
)
from ..logging import logger
from ..models.schemas import LoginRequest, RegisterRequest
from ..net import IPNetwork, resolve_client_ip
from ..security import hash_password, now_iso
from ..throttle import LoginThrottle

router = APIRouter()

# Audit rows are written to the CRM database after the auth database has
# already committed the user/session change. The two files cannot share a
# transaction, so the audit write is best-effort: a failure is logged loudly
# and reported to the caller, but it never turns a completed write into an
# error response (clients would retry a register that already succeeded).
AUDIT_HEADER = "X-Audit-Recorded"


def _write_audit(
    store: MediaHouseStore,
    *,
    actor: str,
    action: str,
    object_type: str,
    object_id: int,
    metadata: dict,
) -> bool:
    """Best-effort audit write; returns whether the row was persisted."""
    try:
        store.record_audit(
            actor=actor,
            action=action,
            object_type=object_type,
            object_id=object_id,
            metadata=metadata,
        )
    except Exception as exc:  # the domain write already committed
        logger.error(
            "audit write failed after a committed change",
            exc=exc,
            action=action,
            actor=actor,
            object_type=object_type,
            object_id=object_id,
        )
        return False
    return True


def _user_payload(user: dict) -> dict:
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user["name"],
        "role": user["role"],
        "created_at": user["created_at"],
    }


def _token_response(token: str, user: dict, expires_at: str) -> JSONResponse:
    body = {"token": token, "user": _user_payload(user), "expires_at": expires_at}
    response = JSONResponse(content=body, status_code=200)
    response.set_cookie(
        "mh_session",
        token,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 7,
        path="/",
    )
    return response


@router.post("/auth/register", status_code=201)
def register(
    payload: RegisterRequest,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> JSONResponse:
    if payload.role not in ("admin", "operator", "viewer"):
        raise bad_request("invalid_role", "role must be admin, operator, or viewer")
    # Account creation is install-wide only. A company-scoped administrator who
    # could submit addresses would learn whether one exists in *any* tenant by
    # reading 409 user_exists versus 201, and masking that is impossible while
    # the account can be verified by signing in afterwards. The refusal runs
    # before any email or company lookup, so the target is never inspected and
    # every attempt gets the same response.
    if company_scope(current) is not None:
        raise forbidden(
            "insufficient_role",
            "only an install-wide administrator may create users",
        )
    if payload.company_id is not None:
        try:
            store.get_company(payload.company_id)
        except NotFoundError:
            raise bad_request("unknown_company", "company_id does not exist") from None
    try:
        created = auth.create_user(
            email=payload.email,
            password=payload.password,
            name=payload.name,
            role=payload.role,
            company_id=payload.company_id,
        )
    except ValueError as exc:
        raise conflict("user_exists", str(exc))
    recorded = _write_audit(
        store,
        actor=current["email"],
        action="user_created",
        object_type="user",
        object_id=created["id"],
        metadata={
            "actor_id": current["id"],
            "target_email": created["email"],
            "role": created["role"],
            "company_id": created["company_id"],
        },
    )
    response = JSONResponse(status_code=201, content={"user": _user_payload(created)})
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return response


@router.post("/auth/login", status_code=200)
def login(
    payload: LoginRequest,
    request: Request,
    auth: AuthStore = Depends(get_auth),
    email_throttle: LoginThrottle = Depends(get_login_email_throttle),
    ip_throttle: LoginThrottle = Depends(get_login_ip_throttle),
    trusted_proxies: tuple[IPNetwork, ...] = Depends(get_trusted_proxies),
) -> JSONResponse:
    email_key = payload.email.strip().lower()
    client_ip = resolve_client_ip(request, trusted_proxies)

    # Locked-out keys are refused before the password is even checked, so a
    # throttled attacker learns nothing new about the account.
    retry_after = max(email_throttle.retry_after(email_key), ip_throttle.retry_after(client_ip))
    if retry_after:
        raise too_many_requests(
            "too_many_attempts",
            "Too many failed sign-in attempts; try again later",
            retry_after,
        )

    result = auth.authenticate(payload.email, payload.password)
    if result is None:
        email_lock = email_throttle.record_failure(email_key)
        ip_lock = ip_throttle.record_failure(client_ip)
        if email_lock or ip_lock:
            raise too_many_requests(
                "too_many_attempts",
                "Too many failed sign-in attempts; try again later",
                max(email_lock, ip_lock),
            )
        raise unauthorized("invalid_credentials", "Email or password is incorrect")

    # A successful sign-in clears the counters for both keys.
    email_throttle.clear(email_key)
    ip_throttle.clear(client_ip)

    body = {"token": result["token"], "user": _user_payload(result["user"]), "expires_at": result["expires_at"]}
    response = JSONResponse(content=body, status_code=200)
    response.set_cookie(
        "mh_session",
        result["token"],
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 7,
        path="/",
    )
    return response


@router.get("/auth/me", status_code=200)
def me(current: dict = Depends(get_current_user)) -> dict:
    return _user_payload(current)


@router.get("/auth/users", status_code=200)
def list_users(
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
) -> list[dict]:
    """Admin-only listing, narrowed to the caller's company when it is scoped.

    A company-scoped administrator sees only accounts whose ``company_id``
    matches its own; company-less (install-wide) accounts and other tenants'
    users are never included. Only an unscoped administrator sees every account.
    """
    scope = company_scope(current)
    users = auth.list_users() if scope is None else auth.list_users_for_company(scope)
    return [_user_payload(user) for user in users]


@router.delete("/auth/revoke", status_code=204)
def revoke(current: dict = Depends(get_current_user), auth: AuthStore = Depends(get_auth)) -> None:
    if auth.delete_sessions_for_user(current["id"]) == 0:
        raise unauthorized("missing_or_invalid_token", "No active session to revoke")


@router.post("/auth/reset-password", status_code=204)
def reset_password(
    payload: LoginRequest,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> None:
    """Admin-only: reset a user's password and invalidate all sessions atomically."""
    user = auth.get_user_by_email(payload.email)

    # A company-scoped administrator may only reset passwords inside its own
    # company. The bootstrap ``admin@local`` account has no company, so it stays
    # reachable only by an unscoped administrator.
    #
    # Out-of-scope targets are reported exactly like unknown addresses: a scoped
    # admin must not be able to tell whether another tenant's email exists.
    scope = company_scope(current)
    if user is None or (scope is not None and user["company_id"] != scope):
        raise not_found("not_found", "User not found")

    # The password change and the session revocation commit together.
    with auth.connection:
        auth.connection.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (hash_password(payload.password), now_iso(), user["id"]),
        )
        auth.connection.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))

    recorded = _write_audit(
        store,
        actor=current["email"],
        action="password_reset",
        object_type="user",
        object_id=user["id"],
        metadata={
            "actor_id": current["id"],
            "target_email": user["email"],
            "target_user_id": user["id"],
            "company_id": user["company_id"],
        },
    )
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
