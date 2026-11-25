"""Authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore

from ..config import Settings
from ..db import AuthStore
from ..deps import admin_only, company_scope, get_auth, get_current_user, get_store
from ..exceptions import bad_request, conflict, forbidden, not_found, unauthorized
from ..models.schemas import LoginRequest, RegisterRequest
from ..security import hash_password, now_iso

router = APIRouter()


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
    if payload.role in ("operator", "admin") and current["role"] != "admin":
        raise forbidden("insufficient_role", "Only admins may create operator/admin users")
    # A company-scoped administrator may only provision users in its own
    # company, and must not be able to create a company-less (install-wide) user.
    scope = company_scope(current)
    if scope is not None and payload.company_id != scope:
        raise forbidden("cross_tenant_scope", "you may only create users for your own company")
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
    return JSONResponse(status_code=201, content={"user": _user_payload(created)})


@router.post("/auth/login", status_code=200)
def login(payload: LoginRequest, request: Request, auth: AuthStore = Depends(get_auth)) -> JSONResponse:
    result = auth.authenticate(payload.email, payload.password)
    if result is None:
        raise unauthorized("invalid_credentials", "Email or password is incorrect")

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


@router.delete("/auth/revoke", status_code=204)
def revoke(current: dict = Depends(get_current_user), auth: AuthStore = Depends(get_auth)) -> None:
    if auth.delete_sessions_for_user(current["id"]) == 0:
        raise unauthorized("missing_or_invalid_token", "No active session to revoke")


@router.post("/auth/reset-password", status_code=204)
def reset_password(
    payload: LoginRequest,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
) -> None:
    """Admin-only: reset a user's password and invalidate all sessions atomically."""
    user = auth.get_user_by_email(payload.email)
    if user is None:
        raise not_found("not_found", "User not found")

    # A company-scoped administrator may only reset passwords inside its own
    # company. The bootstrap ``admin@local`` account has no company, so it stays
    # reachable only by an unscoped administrator.
    scope = company_scope(current)
    if scope is not None and user.get("company_id") != scope:
        raise forbidden("cross_tenant_scope", "you may only reset passwords for your own company")

    # Begin transaction: update password hash and invalidate sessions atomically
    try:
        # Update password hash in database
        auth.connection.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (hash_password(payload.password), now_iso(), user["id"]),
        )
        # Invalidate all sessions for this user after password change - atomic with password update
        auth.connection.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        auth.connection.commit()
    except Exception:
        auth.connection.rollback()
        raise