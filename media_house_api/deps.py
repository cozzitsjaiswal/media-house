"""Dependency injection helpers for the API.

These resolve the store, auth store, and the authenticated current user from the
request instead of threading them through every endpoint.
"""

from __future__ import annotations

from typing import Annotated, Callable

from fastapi import Depends, Header, Request, status
from fastapi import HTTPException as FastAPIHTTPException

from media_house.store import MediaHouseStore

from .config import Settings
from .db import AuthStore
from .exceptions import forbidden, unauthorized
from .security import now_iso, is_operator_role


def get_store(request: Request) -> MediaHouseStore:
    return request.app.state.store


def get_auth(request: Request) -> AuthStore:
    return request.app.state.auth


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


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
    if session is None or session["expires_at"] < now_iso():
        raise unauthorized("missing_or_invalid_token", "Token missing, expired, or revoked")
    user = auth.get_user(session["user_id"])
    if user is None:
        raise unauthorized("missing_or_invalid_token", "User no longer exists")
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
