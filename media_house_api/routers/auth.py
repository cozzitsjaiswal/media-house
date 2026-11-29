"""Authentication endpoints."""

from __future__ import annotations

import csv
import io
import json

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse

from media_house.errors import NotFoundError
from media_house.store import MediaHouseStore

from ..config import Settings
from ..db import AuthStore, LastAdminError
from ..deps import (
    admin_only,
    company_scope,
    get_auth,
    get_current_user,
    get_login_email_throttle,
    get_login_ip_throttle,
    get_store,
    get_token,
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
from ..models.schemas import (
    InvitationAcceptRequest,
    InvitationRequest,
    LoginRequest,
    PasswordChangeRequest,
    PasswordResetAcceptRequest,
    RegisterRequest,
    RoleUpdateRequest,
)
from ..net import IPNetwork, resolve_client_ip
from ..pagination import PageParams, page_params, paginate, parse_cursor
from ..security import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    canonical_email,
    now_iso,
    password_policy_error,
    verify_password,
)
from ..throttle import LoginThrottle

router = APIRouter()

# Audit rows are written to the CRM database after the auth database has
# already committed the user/session change. The two files cannot share a
# transaction, so the audit write is best-effort: a failure is logged loudly
# and reported to the caller, but it never turns a completed write into an
# error response (clients would retry a register that already succeeded). The
# same helper records rejected credentials, where no domain write happened, so
# its failure path must not assume one did.
AUDIT_HEADER = "X-Audit-Recorded"


def _require_password_policy(password: str) -> None:
    """Reject a password outside the length policy before it is hashed."""
    message = password_policy_error(password)
    if message is not None:
        raise bad_request("invalid_password", message)


def _write_audit(
    store: MediaHouseStore,
    *,
    actor: str,
    action: str,
    object_type: str,
    object_id: int | None,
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
    except Exception as exc:  # never fail the request over the audit row
        logger.error(
            "audit write failed",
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
        "active": not user.get("deactivated_at"),
        "created_at": user["created_at"],
    }


def _scoped_target_user(user_id: int, current: dict, auth: AuthStore) -> dict:
    """Fetch a user this administrator may manage.

    Another tenant's account answers exactly like a missing id, so a scoped
    administrator cannot enumerate users outside its company.
    """
    user = auth.get_user(user_id)
    scope = company_scope(current)
    if user is None or (scope is not None and user["company_id"] != scope):
        raise not_found("user_not_found", "User not found")
    return user


def _reject_self_modification(current: dict, target: dict) -> None:
    """Refuse changes that could strand the only administrator."""
    if target["id"] == current["id"]:
        raise bad_request(
            "cannot_modify_self",
            "you may not change your own role or activation state",
        )


def _invitation_payload(invitation: dict, now: str) -> dict:
    """Public view of an invitation. Never includes the token digest."""
    if invitation["accepted_at"]:
        status = "accepted"
    elif invitation["revoked_at"]:
        status = "revoked"
    elif invitation["expires_at"] <= now:
        status = "expired"
    else:
        status = "pending"
    return {
        "id": invitation["id"],
        "email": invitation["email"],
        "name": invitation["name"],
        "role": invitation["role"],
        "company_id": invitation["company_id"],
        "created_at": invitation["created_at"],
        "expires_at": invitation["expires_at"],
        "status": status,
    }


def _login_response(token: str, user: dict, expires_at: str) -> JSONResponse:
    """Return the bearer token once, in the body only.

    The token is not also stored in a cookie: nothing reads a cookie, so a
    second copy of the credential would only widen the exposure and outlive a
    logout that deletes the session row.
    """
    body = {"token": token, "user": _user_payload(user), "expires_at": expires_at}
    return JSONResponse(content=body, status_code=200)


@router.post("/auth/register", status_code=201)
def register(
    payload: RegisterRequest,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> JSONResponse:
    if payload.role not in ("admin", "operator", "viewer"):
        raise bad_request("invalid_role", "role must be admin, operator, or viewer")
    _require_password_policy(payload.password)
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
    audit = {
        "actor": current["email"],
        "action": "user_created",
        "object_type": "user",
        # The store fills the new id inside the insert transaction.
        "object_id": None,
        "metadata": {
            "actor_id": current["id"],
            "target_email": canonical_email(payload.email),
            "role": payload.role,
            "company_id": payload.company_id,
        },
    }
    try:
        created = auth.create_user(
            email=payload.email,
            password=payload.password,
            name=payload.name,
            role=payload.role,
            company_id=payload.company_id,
            audit=audit,
        )
    except ValueError as exc:
        raise conflict("user_exists", str(exc))
    recorded = _write_audit(store, **audit)
    response = JSONResponse(status_code=201, content={"user": _user_payload(created)})
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return response


@router.post("/auth/login", status_code=200)
def login(
    payload: LoginRequest,
    request: Request,
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
    email_throttle: LoginThrottle = Depends(get_login_email_throttle),
    ip_throttle: LoginThrottle = Depends(get_login_ip_throttle),
    trusted_proxies: tuple[IPNetwork, ...] = Depends(get_trusted_proxies),
) -> JSONResponse:
    email_key = canonical_email(payload.email)
    client_ip = resolve_client_ip(request, trusted_proxies)
    user_agent = request.headers.get("user-agent", "")

    # Locked-out keys are refused before the password is even checked, so a
    # throttled attacker learns nothing new about the account. The attempt is
    # reserved in the same critical section as the check, so a burst of
    # concurrent guesses cannot all pass before any failure is recorded.
    email_wait = email_throttle.reserve(email_key, source=client_ip)
    ip_wait = ip_throttle.reserve(client_ip)
    retry_after = max(email_wait, ip_wait)
    if retry_after:
        # Give back a reservation that will not be used; the refused key made
        # the decision.
        if not email_wait:
            email_throttle.release(email_key, source=client_ip)
        if not ip_wait:
            ip_throttle.release(client_ip)
        # The lockout was recorded when its threshold was crossed. Repeating a
        # locked attempt writes nothing, so an attacker cannot grow the audit
        # table without bound from this unauthenticated endpoint.
        raise too_many_requests(
            "too_many_attempts",
            "Too many failed sign-in attempts; try again later",
            retry_after,
        )

    try:
        result = auth.authenticate(
            payload.email,
            payload.password,
            ip=client_ip,
            user_agent=user_agent,
        )
    except BaseException:
        # An unexpected failure produced no sign-in outcome, so it must not
        # leave the reservations behind counting toward the threshold.
        email_throttle.release(email_key, source=client_ip)
        ip_throttle.release(client_ip)
        raise
    if result is None:
        email_lock = email_throttle.record_failure(email_key, source=client_ip)
        ip_lock = ip_throttle.record_failure(client_ip)
        # The submitted address is a claim, not a verified identity, so it goes
        # in metadata and the actor stays anonymous. Neither the password nor
        # any token is recorded.
        _write_audit(
            store,
            actor="unauthenticated",
            action="login_failed",
            object_type="login",
            object_id=None,
            metadata={
                "email": email_key,
                "ip": client_ip,
                "user_agent": user_agent,
                "reason": "invalid_credentials",
            },
        )
        if email_lock or ip_lock:
            _write_audit(
                store,
                actor="unauthenticated",
                action="login_locked_out",
                object_type="login",
                object_id=None,
                metadata={
                    "email": email_key,
                    "ip": client_ip,
                    "email_locked": bool(email_lock),
                    "ip_locked": bool(ip_lock),
                    "retry_after": max(email_lock, ip_lock),
                },
            )
            raise too_many_requests(
                "too_many_attempts",
                "Too many failed sign-in attempts; try again later",
                max(email_lock, ip_lock),
            )
        raise unauthorized("invalid_credentials", "Email or password is incorrect")

    # A successful sign-in clears the counters for both keys.
    email_throttle.clear(email_key)
    ip_throttle.clear(client_ip)

    user = result["user"]
    recorded = _write_audit(
        store,
        actor=user["email"],
        action="login_succeeded",
        object_type="user",
        object_id=user["id"],
        metadata={
            "user_id": user["id"],
            "company_id": user["company_id"],
            "role": user["role"],
            "ip": client_ip,
            "user_agent": user_agent,
        },
    )

    response = _login_response(result["token"], user, result["expires_at"])
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return response


@router.get("/auth/me", status_code=200)
def me(current: dict = Depends(get_current_user)) -> dict:
    return _user_payload(current)


def _audit_row_public(row: dict) -> dict:
    """Return the safe view of an auth audit row (metadata is trusted data)."""
    return {
        "id": row["id"],
        "actor": row["actor"],
        "action": row["action"],
        "object_type": row["object_type"],
        "object_id": row["object_id"],
        "metadata": json.loads(row["metadata"]),
        "occurred_at": row["occurred_at"],
    }


def _audit_csv(rows: list[dict]) -> str:
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        ["id", "actor", "action", "object_type", "object_id", "metadata", "occurred_at"]
    )
    for row in rows:
        writer.writerow(
            [
                row["id"],
                row["actor"],
                row["action"],
                row["object_type"],
                row["object_id"],
                json.dumps(row["metadata"], sort_keys=True, separators=(",", ":")),
                row["occurred_at"],
            ]
        )
    return output.getvalue()


@router.get("/auth/audit", status_code=200, response_model=None)
def list_auth_audit(
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    action: str | None = Query(default=None),
    occurred_from: str | None = Query(default=None),
    occurred_to: str | None = Query(default=None),
    after: str | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    format: str = Query(default="json"),
) -> dict | Response:
    """Admin-only append-only audit ledger for the auth database.

    Scoped administrators see only rows tagged with their own `company_id`;
    company-less rows are visible only to an install-wide administrator.
    Timestamps use the same ISO-8601 UTC strings as the stored rows.
    """
    if format not in ("json", "csv"):
        raise bad_request("invalid_format", "format must be json or csv")
    cursor = parse_cursor(after)
    # Tenant scoping is applied in SQL, so the fetched page contains only rows
    # the caller is allowed to see and the cursor is stable for that scope.
    stored = auth.list_audit(
        action=action,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        company_id=company_scope(current),
        after=cursor,
        limit=limit + 1,
    )
    has_more = len(stored) > limit
    next_cursor = stored[limit - 1]["id"] if has_more and limit else None
    visible = stored[:limit]
    if format == "csv":
        return Response(
            content=_audit_csv([_audit_row_public(row) for row in visible]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="auth-audit.csv"',
                "X-Next-Cursor": str(next_cursor or ""),
                "X-Has-More": "true" if has_more else "false",
            },
        )
    return {
        "items": [_audit_row_public(row) for row in visible],
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


@router.get("/auth/users", status_code=200)
def list_users(
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    page: PageParams = Depends(page_params),
    paginated: bool = Query(default=False),
) -> dict | list[dict]:
    """Admin-only. A scoped admin sees only its own company's accounts.

    ``paginated=true`` returns ``{items, next_cursor, has_more}``; the default
    keeps the original flat array for existing clients. Both forms cap a page
    at ``page.limit``.
    """
    rows = auth.list_users(
        company_scope(current), limit=page.limit + 1, after=page.after
    )
    items = [_user_payload(row) for row in rows]
    result = paginate(items, page)
    return result if paginated else result["items"]


@router.post("/auth/users/{user_id}/deactivate", status_code=200)
def deactivate_user(
    user_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Admin-only: disable sign-in and revoke every live session.

    Deactivation keeps the account and its rows; it only blocks authentication
    and drops the sessions the user already holds. Reactivation restores
    sign-in without touching the password. A company's last active
    administrator cannot be deactivated, so the tenant stays manageable.
    """
    user = _scoped_target_user(user_id, current, auth)
    _reject_self_modification(current, user)
    audit = {
        "actor": current["email"],
        "action": "user_deactivated",
        "object_type": "user",
        "object_id": user_id,
        "metadata": {
            "actor_id": current["id"],
            "target_email": user["email"],
            "target_user_id": user["id"],
            "company_id": user["company_id"],
        },
    }
    try:
        updated = auth.set_user_active(user_id, active=False, audit=audit)
    except LastAdminError:
        raise conflict(
            "last_admin",
            "The last active administrator cannot be deactivated",
        ) from None
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return _user_payload(updated)


@router.post("/auth/users/{user_id}/reactivate", status_code=200)
def reactivate_user(
    user_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Admin-only: re-enable sign-in for a deactivated account."""
    user = _scoped_target_user(user_id, current, auth)
    _reject_self_modification(current, user)
    audit = {
        "actor": current["email"],
        "action": "user_reactivated",
        "object_type": "user",
        "object_id": user_id,
        "metadata": {
            "actor_id": current["id"],
            "target_email": user["email"],
            "target_user_id": user["id"],
            "company_id": user["company_id"],
        },
    }
    updated = auth.set_user_active(user_id, active=True, audit=audit)
    if updated is None:
        raise not_found("user_not_found", "User not found")
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return _user_payload(updated)


@router.post("/auth/users/{user_id}/unlock-login", status_code=200)
def unlock_login(
    user_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
    email_throttle: LoginThrottle = Depends(get_login_email_throttle),
) -> dict:
    """Admin-only: clear the sign-in throttle counters for one account.

    A distributed attack can still lock an account for the lockout window. This
    clears the account-wide bucket and every per-source counter under it, so
    the user can sign in again immediately. The per-address throttle is not
    touched: unlocking an account must not also unthrottle the source that was
    attacking it. Idempotent, and audited either way.
    """
    user = _scoped_target_user(user_id, current, auth)
    email = canonical_email(user["email"])
    audit = {
        "actor": current["email"],
        "action": "login_lockout_cleared",
        "object_type": "user",
        "object_id": user_id,
        "metadata": {
            "actor_id": current["id"],
            "target_email": user["email"],
            "target_user_id": user["id"],
            "company_id": user["company_id"],
        },
    }
    was_throttled = email_throttle.clear(email, audit=audit)
    recorded = _write_audit(
        store,
        **{**audit, "metadata": {**audit["metadata"], "was_throttled": was_throttled}},
    )
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"email": user["email"], "was_throttled": was_throttled}


@router.patch("/auth/users/{user_id}/role", status_code=200)
def change_user_role(
    user_id: int,
    payload: RoleUpdateRequest,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Admin-only: set a user's role; the change applies on the next request.

    The role is read from the account row for every authenticated request, so
    a demotion needs no session revocation to take effect. A company-scoped
    administrator may manage its own tenant's users but may not mint another
    administrator, matching the invitation rules. A company's last active
    administrator cannot be demoted, so the tenant stays manageable.
    """
    if payload.role not in ("admin", "operator", "viewer"):
        raise bad_request("invalid_role", "role must be admin, operator, or viewer")
    user = _scoped_target_user(user_id, current, auth)
    _reject_self_modification(current, user)
    if payload.role == "admin" and company_scope(current) is not None:
        raise forbidden(
            "insufficient_role",
            "only an install-wide administrator may grant the admin role",
        )
    audit = {
        "actor": current["email"],
        "action": "user_role_changed",
        "object_type": "user",
        "object_id": user_id,
        "metadata": {
            "actor_id": current["id"],
            "target_email": user["email"],
            "target_user_id": user["id"],
            "company_id": user["company_id"],
            "previous_role": user["role"],
            "role": payload.role,
        },
    }
    try:
        updated = auth.update_user_role(user_id, payload.role, audit=audit)
    except LastAdminError:
        raise conflict(
            "last_admin",
            "The last active administrator cannot be demoted",
        ) from None
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return _user_payload(updated)


@router.post("/auth/invitations", status_code=202)
def create_invitation(
    payload: InvitationRequest,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Create a pending invitation; the response never confirms account state.

    No user lookup happens here, so an admin cannot use the response to learn
    whether an address is already registered. The invitation token is not
    returned to the creator: an install-wide administrator mints a delivery
    link with ``POST /auth/invitations/{id}/link`` and hands it over manually.
    """
    if payload.role not in ("operator", "viewer"):
        raise bad_request("invalid_role", "invitations may only grant operator or viewer")
    scope = company_scope(current)
    if scope is not None and payload.company_id is not None and payload.company_id != scope:
        raise forbidden("cross_tenant_scope", "you may only invite users to your own company")
    company_id = scope if scope is not None else payload.company_id
    if company_id is None:
        raise bad_request(
            "company_id_required",
            "company_id is required for an install-wide administrator",
        )
    try:
        store.get_company(company_id)
    except NotFoundError:
        raise bad_request("unknown_company", "company_id does not exist") from None

    invitation = auth.create_invitation(
        email=payload.email,
        name=payload.name,
        role=payload.role,
        company_id=company_id,
        created_by=current["id"],
    )
    recorded = _write_audit(
        store,
        actor=current["email"],
        action="invitation_created",
        object_type="invitation",
        object_id=invitation["id"],
        metadata={
            "actor_id": current["id"],
            "target_email": invitation["email"],
            "role": invitation["role"],
            "company_id": invitation["company_id"],
        },
    )
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"status": "invited"}


@router.get("/auth/invitations", status_code=200)
def list_invitations(
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    page: PageParams = Depends(page_params),
    paginated: bool = Query(default=False),
) -> dict | list[dict]:
    """Admin-only. A scoped admin sees only invitations for its own company."""
    now = now_iso()
    rows = auth.list_invitations(
        company_scope(current), limit=page.limit + 1, after=page.after
    )
    items = [_invitation_payload(row, now) for row in rows]
    result = paginate(items, page)
    return result if paginated else result["items"]


@router.post("/auth/invitations/{invitation_id}/link", status_code=200)
def issue_invitation_link(
    invitation_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Mint a fresh delivery link for a pending invitation (manual handover).

    Only an install-wide administrator may read a token, and doing so rotates
    it: a company-scoped admin cannot obtain a link and therefore cannot redeem
    an invitation to probe whether an address exists.
    """
    if company_scope(current) is not None:
        raise forbidden(
            "insufficient_role",
            "only an install-wide administrator may issue invitation links",
        )
    result = auth.issue_invitation_link(invitation_id)
    if result is None:
        raise not_found("invitation_not_found", "Invitation not found")
    invitation, token = result
    recorded = _write_audit(
        store,
        actor=current["email"],
        action="invitation_link_issued",
        object_type="invitation",
        object_id=invitation["id"],
        metadata={
            "actor_id": current["id"],
            "target_email": invitation["email"],
            "company_id": invitation["company_id"],
        },
    )
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"token": token, "expires_at": invitation["expires_at"]}


@router.post("/auth/invitations/accept", status_code=201)
def accept_invitation(
    payload: InvitationAcceptRequest,
    response: Response,
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Redeem an invitation. Role and company come from the invitation row."""
    _require_password_policy(payload.password)
    # The store builds the audit row from the invitation it claims: the actor,
    # role and company are the invitation's, and the new user id exists only
    # inside the transaction.
    audit: dict = {}
    user = auth.accept_invitation(payload.token, payload.password, audit_out=audit)
    if user is None:
        raise bad_request("invalid_invitation", "Invitation is invalid or expired")
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"user": _user_payload(user)}


@router.delete("/auth/invitations/{invitation_id}", status_code=204)
def revoke_invitation(
    invitation_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> None:
    """Revoke a pending invitation; a scoped admin only reaches its own company."""
    invitation = auth.revoke_invitation(invitation_id, company_scope(current))
    if invitation is None:
        raise not_found("invitation_not_found", "Invitation not found")
    recorded = _write_audit(
        store,
        actor=current["email"],
        action="invitation_revoked",
        object_type="invitation",
        object_id=invitation["id"],
        metadata={
            "actor_id": current["id"],
            "target_email": invitation["email"],
            "company_id": invitation["company_id"],
        },
    )
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"


@router.delete("/auth/revoke", status_code=204)
def revoke(
    response: Response,
    current: dict = Depends(get_current_user),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> None:
    audit = {
        "actor": current["email"],
        "action": "logout_succeeded",
        "object_type": "user",
        "object_id": current["id"],
        "metadata": {
            "actor_id": current["id"],
            "company_id": current["company_id"],
        },
    }
    revoked = auth.delete_sessions_for_user(current["id"], audit=audit)
    if revoked == 0:
        raise unauthorized("missing_or_invalid_token", "No active session to revoke")
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"


@router.get("/auth/sessions", status_code=200)
def list_sessions(
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    page: PageParams = Depends(page_params),
    paginated: bool = Query(default=False),
) -> dict | list[dict]:
    """Admin-only: list live sessions.

    A company-scoped administrator sees only its own company's sessions, and
    expired rows are never listed. The bearer-token digest is not returned.
    """
    rows = auth.list_sessions(
        company_scope(current), limit=page.limit + 1, after=page.after
    )
    result = paginate(rows, page)
    return result if paginated else result["items"]


@router.get("/auth/sessions/me", status_code=200)
def list_my_sessions(
    current: dict = Depends(get_current_user),
    auth: AuthStore = Depends(get_auth),
    page: PageParams = Depends(page_params),
    paginated: bool = Query(default=False),
) -> dict | list[dict]:
    """Any authenticated caller: list only its own live sessions.

    The payload matches the admin listing, so the caller's current session is
    present in it; no token digest is returned.
    """
    rows = auth.list_sessions(
        user_id=current["id"], limit=page.limit + 1, after=page.after
    )
    result = paginate(rows, page)
    return result if paginated else result["items"]


@router.post("/auth/sessions/{session_id}/revoke", status_code=204)
def revoke_session(
    session_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> None:
    """Admin-only: revoke one session, scoped to the caller's company.

    A session belonging to another tenant answers exactly like an unknown id,
    so the endpoint cannot be used to probe or cut off other tenants.
    """
    audit = {
        "actor": current["email"],
        "action": "session_revoked",
        "object_type": "session",
        "object_id": session_id,
        "metadata": {"actor_id": current["id"]},
    }
    session = auth.revoke_session(session_id, company_scope(current), audit=audit)
    if session is None:
        raise not_found("session_not_found", "Session not found")
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"


@router.post("/auth/sessions/me/{session_id}/revoke", status_code=204)
def revoke_my_session(
    session_id: int,
    response: Response,
    current: dict = Depends(get_current_user),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> None:
    """Any authenticated caller: revoke one of its own sessions.

    The lookup is narrowed to the caller's account, so another account's
    session id answers exactly like an unknown id and cannot be probed or cut
    off without an administrator.
    """
    audit = {
        "actor": current["email"],
        "action": "session_revoked_self",
        "object_type": "session",
        "object_id": session_id,
        # The target is the actor here; the store adds the session's own
        # account so the row stands on its own.
        "metadata": {
            "actor_id": current["id"],
            "company_id": current["company_id"],
        },
    }
    session = auth.revoke_session(
        session_id, user_id=current["id"], audit=audit
    )
    if session is None:
        raise not_found("session_not_found", "Session not found")
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"


@router.post("/auth/users/{user_id}/sessions/revoke", status_code=200)
def revoke_sessions_for_user(
    user_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Admin-only: revoke every session of one account without deactivating it.

    This is the surgical answer to "signed in somewhere suspicious": the
    password and the account stay usable, only the live tokens go. Scoping
    matches the other account-management endpoints.
    """
    user = _scoped_target_user(user_id, current, auth)
    audit = {
        "actor": current["email"],
        "action": "sessions_revoked",
        "object_type": "user",
        "object_id": user_id,
        "metadata": {
            "actor_id": current["id"],
            "target_user_id": user["id"],
            "target_email": user["email"],
            "company_id": user["company_id"],
        },
    }
    revoked = auth.delete_sessions_for_user(user_id, audit=audit)
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"revoked": revoked}


@router.post("/auth/password-change", status_code=204)
def change_own_password(
    payload: PasswordChangeRequest,
    request: Request,
    response: Response,
    current: dict = Depends(get_current_user),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
    email_throttle: LoginThrottle = Depends(get_login_email_throttle),
) -> None:
    """Rotate the caller's own password and sign out its other sessions.

    Confirming the current password keeps a stolen token from becoming a
    permanent takeover. Wrong guesses advance the same email-keyed counter as
    sign-in, so a stolen token cannot be used to guess the password, and the
    counter is cleared by a successful change. The hash update and the deletion
    of every other session commit together, while the session that made the
    request survives so the caller is not signed out mid-change.
    """
    email_key = canonical_email(current["email"])
    retry_after = email_throttle.reserve(email_key)
    if retry_after:
        raise too_many_requests(
            "too_many_attempts",
            "Too many failed password attempts; try again later",
            retry_after,
        )
    if not verify_password(payload.current_password, current["password_hash"]):
        lock = email_throttle.record_failure(email_key)
        if lock:
            raise too_many_requests(
                "too_many_attempts",
                "Too many failed password attempts; try again later",
                lock,
            )
        raise bad_request("invalid_current_password", "Current password is incorrect")
    # The password was confirmed, so this attempt no longer counts against the
    # limit even if the new password is then rejected by the policy.
    email_throttle.clear(email_key)
    _require_password_policy(payload.new_password)
    audit = {
        "actor": current["email"],
        "action": "password_changed_self",
        "object_type": "user",
        "object_id": current["id"],
        "metadata": {
            "actor_id": current["id"],
            "company_id": current["company_id"],
        },
    }
    revoked = auth.change_password(
        current["id"],
        payload.new_password,
        keep_token=get_token(request),
        audit=audit,
    )
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"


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

    # The policy runs after the lookup so a scoped admin still cannot tell an
    # unknown address (404) from an existing one by sending a short password.
    _require_password_policy(payload.password)

    audit = {
        "actor": current["email"],
        "action": "password_reset",
        "object_type": "user",
        "object_id": user["id"],
        "metadata": {
            "actor_id": current["id"],
            "target_email": user["email"],
            "target_user_id": user["id"],
            "company_id": user["company_id"],
        },
    }
    # No ``keep_token``, so this is the reset case of the same transaction:
    # every session goes and any pending reset link is cleared.
    auth.change_password(user["id"], payload.password, audit=audit)
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"


@router.post("/auth/users/{user_id}/password-reset", status_code=202)
def request_password_reset(
    user_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Open a reset request; an install-wide admin mints the link to deliver.

    The response returns the request id (which is not a credential) but never a
    token, and only an install-wide admin can turn that id into a link, so a
    company-scoped admin cannot hand itself a way into a user's account. A
    request for another tenant's user is reported like an unknown id.
    """
    user = auth.get_user(user_id)
    scope = company_scope(current)
    if user is None or (scope is not None and user["company_id"] != scope):
        raise not_found("user_not_found", "User not found")
    reset = auth.request_password_reset(user_id=user_id, created_by=current["id"])
    recorded = _write_audit(
        store,
        actor=current["email"],
        action="password_reset_requested",
        object_type="user",
        object_id=user_id,
        metadata={
            "actor_id": current["id"],
            "target_email": user["email"],
            "reset_id": reset["id"],
            "company_id": user["company_id"],
        },
    )
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"status": "reset_requested", "reset_id": reset["id"]}


@router.post("/auth/password-resets/{reset_id}/link", status_code=200)
def issue_password_reset_link(
    reset_id: int,
    response: Response,
    current: dict = Depends(admin_only()),
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Mint a single-use reset link for manual handover (install-wide only).

    Rotating the token on every call means a link the admin has already passed
    on stops working as soon as a new one is minted.
    """
    if company_scope(current) is not None:
        raise forbidden(
            "insufficient_role",
            "only an install-wide administrator may issue password reset links",
        )
    result = auth.issue_password_reset_link(reset_id)
    if result is None:
        raise not_found("password_reset_not_found", "Password reset request not found")
    reset, token = result
    user = auth.get_user(reset["user_id"])
    if user is None:  # account removed after the request was opened
        raise not_found("password_reset_not_found", "Password reset request not found")
    recorded = _write_audit(
        store,
        actor=current["email"],
        action="password_reset_link_issued",
        object_type="user",
        object_id=user["id"],
        metadata={
            "actor_id": current["id"],
            "target_email": user["email"],
            "reset_id": reset["id"],
            "company_id": user["company_id"],
        },
    )
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"token": token, "expires_at": reset["expires_at"]}


@router.post("/auth/password-resets/accept", status_code=200)
def accept_password_reset(
    payload: PasswordResetAcceptRequest,
    response: Response,
    auth: AuthStore = Depends(get_auth),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    """Redeem a reset link: set the password and drop every live session."""
    _require_password_policy(payload.password)
    # The audit row is written inside the redemption transaction, so the user
    # has to be known before the claim. A stale or unknown token simply skips
    # the audit and fails the same way as before.
    reset = auth.get_password_reset_by_token(payload.token)
    target = auth.get_user(reset["user_id"]) if reset is not None else None
    audit = None
    if target is not None:
        audit = {
            "actor": target["email"],
            "action": "password_reset_completed",
            "object_type": "user",
            "object_id": target["id"],
            "metadata": {
                "company_id": target["company_id"],
                "role": target["role"],
            },
        }
    user = auth.accept_password_reset(payload.token, payload.password, audit=audit)
    if user is None:
        raise bad_request("invalid_reset", "Password reset link is invalid or expired")
    recorded = _write_audit(store, **audit)
    response.headers[AUDIT_HEADER] = "true" if recorded else "false"
    return {"status": "password_reset"}
