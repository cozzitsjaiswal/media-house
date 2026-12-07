"""FastAPI application factory for the Media House API.

``create_app(settings=...)`` builds a fully configured ASGI app. It is also the
entry point for tests so each test can run against an isolated SQLite file.

The app depends on two stores:
  * ``MediaHouseStore`` (CRM/pipeline) - passed ``settings.database_path``
  * ``AuthStore`` (users/sessions)     - passed ``settings.auth_database_path``
"""

from __future__ import annotations

import math
import os
import secrets
import sys
import threading
import time
from typing import Iterable

import re

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.requests import Request
from fastapi.responses import JSONResponse

from media_house.store import MediaHouseStore
from .throttle import build_email_throttle, build_ip_throttle
from .security import password_policy_error
from .net import parse_trusted_proxies, _is_trusted
from .db import AuthStore
from .jobs import JobStore

from .config import Settings, load_production_settings, load_settings
from media_house.errors import ValidationError
from . import request_id as request_id_state
from .logging import logger

from .routers import (
    auth as auth_router,
    companies as companies_router,
    prospects as prospects_router,
    outreach as outreach_router,
    business as business_router,
    audit as audit_router,
    leads_import as leads_import_router,
    client_requirements as requirements_router,
    proposals as proposals_router,
    meetings as meetings_router,
    invoices as invoices_router,
    portal as portal_router,
    analytics as analytics_router,
    support as support_router,
    renewals as renewals_router,
    jobs as jobs_router,
    webhooks as webhooks_router,
    health as health_router,
    root as root_router,
    admin as admin_router,
)
from .static import router as static_router

__all__ = ["create_app"]


# Rate-limit ceilings, keyed by "METHOD:<path template>". A template is the
# route pattern FastAPI registered (``/api/jobs/{job_id}/retry``), so one entry
# covers every id; a literal path is simply a template with no parameters.
#
# These are DoS/abuse ceilings, not credential policy: the SQLite-backed
# sign-in throttle in ``.throttle`` still decides when an account is locked,
# and it is keyed per account so one busy office IP cannot lock everyone out.
# Values are chosen so a real operator or client never trips them in normal use
# (an operator acts at human pace; a provider fans out in batches).
per_endpoint_rate_limits: dict[str, dict] = {
    # ---- sign-in and unauthenticated token endpoints -----------------------
    # A whole office signs in through one NAT address, so this clears a burst
    # of humans; guessing is stopped by the per-account throttle, not here.
    "POST:/api/auth/login": {"limit": 60, "window_seconds": 60},
    # Accepting an invitation / reset token is unauthenticated and costs a
    # token lookup, so it is the cheapest thing to spray.
    "POST:/api/auth/invitations/accept": {"limit": 10, "window_seconds": 60},
    "POST:/api/auth/password-resets/accept": {"limit": 10, "window_seconds": 60},
    "POST:/api/auth/password-change": {"limit": 20, "window_seconds": 60},
    "DELETE:/api/auth/revoke": {"limit": 30, "window_seconds": 60},
    # ---- account administration (admin-only) --------------------------------
    "POST:/api/auth/register": {"limit": 15, "window_seconds": 60},
    "POST:/api/auth/invitations": {"limit": 30, "window_seconds": 60},
    "POST:/api/auth/reset-password": {"limit": 30, "window_seconds": 60},
    # Per-user administration: human-paced, one call per decision, so a
    # scripted loop cannot rewrite a tenant's access in seconds.
    "POST:/api/auth/users/{user_id}/deactivate": {"limit": 30, "window_seconds": 60},
    "POST:/api/auth/users/{user_id}/reactivate": {"limit": 30, "window_seconds": 60},
    "POST:/api/auth/users/{user_id}/unlock-login": {"limit": 30, "window_seconds": 60},
    "PATCH:/api/auth/users/{user_id}/role": {"limit": 30, "window_seconds": 60},
    "POST:/api/auth/users/{user_id}/sessions/revoke": {"limit": 30, "window_seconds": 60},
    # Mints a single-use reset link (and, in production, an email).
    "POST:/api/auth/users/{user_id}/password-reset": {"limit": 20, "window_seconds": 60},
    "POST:/api/auth/invitations/{invitation_id}/link": {"limit": 30, "window_seconds": 60},
    "POST:/api/auth/password-resets/{reset_id}/link": {"limit": 30, "window_seconds": 60},
    "DELETE:/api/auth/invitations/{invitation_id}": {"limit": 30, "window_seconds": 60},
    # Signing a device out is self-service and a user may sweep a long list.
    "POST:/api/auth/sessions/{session_id}/revoke": {"limit": 60, "window_seconds": 60},
    "POST:/api/auth/sessions/me/{session_id}/revoke": {"limit": 60, "window_seconds": 60},
    # ---- CRM writes ---------------------------------------------------------
    "POST:/api/companies": {"limit": 60, "window_seconds": 60},
    "PUT:/api/companies/{company_id}": {"limit": 60, "window_seconds": 60},
    "POST:/api/prospects": {"limit": 60, "window_seconds": 60},
    "PUT:/api/prospects/{prospect_id}": {"limit": 60, "window_seconds": 60},
    "POST:/api/prospects/{prospect_id}/status": {"limit": 60, "window_seconds": 60},
    "POST:/api/prospects/{prospect_id}/evidence": {"limit": 60, "window_seconds": 60},
    "POST:/api/leads/import": {"limit": 12, "window_seconds": 60},
    # ---- delivery / approvals ----------------------------------------------
    "POST:/api/service-packages": {"limit": 30, "window_seconds": 60},
    "PUT:/api/service-packages/{package_id}": {"limit": 30, "window_seconds": 60},
    "POST:/api/prospects/{prospect_id}/orders": {"limit": 60, "window_seconds": 60},
    # Money movement: recording a payment or marking an invoice paid is
    # human-paced, and a loop here is an accounting incident, not a load test.
    "POST:/api/orders/{order_id}/payments": {"limit": 30, "window_seconds": 60},
    "POST:/api/invoices": {"limit": 60, "window_seconds": 60},
    "POST:/api/invoices/{invoice_id}/pay": {"limit": 30, "window_seconds": 60},
    "POST:/api/invoices/{invoice_id}/verify": {"limit": 30, "window_seconds": 60},
    "POST:/api/client-requirements": {"limit": 60, "window_seconds": 60},
    "PATCH:/api/client-requirements/{client_requirement_id}": {"limit": 60, "window_seconds": 60},
    "POST:/api/client-requirements/{client_requirement_id}/approve": {"limit": 30, "window_seconds": 60},
    "POST:/api/proposals": {"limit": 60, "window_seconds": 60},
    "PATCH:/api/proposals/{proposal_id}": {"limit": 60, "window_seconds": 60},
    "POST:/api/proposals/{proposal_id}/approve": {"limit": 30, "window_seconds": 60},
    "POST:/api/meetings": {"limit": 60, "window_seconds": 60},
    "PATCH:/api/meetings/{meeting_id}": {"limit": 60, "window_seconds": 60},
    "POST:/api/meetings/{meeting_id}/cancel": {"limit": 60, "window_seconds": 60},
    "POST:/api/meetings/{meeting_id}/complete": {"limit": 60, "window_seconds": 60},
    "POST:/api/meetings/{meeting_id}/no-show": {"limit": 60, "window_seconds": 60},
    "POST:/api/support-tickets": {"limit": 60, "window_seconds": 60},
    "PATCH:/api/support-tickets/{ticket_id}": {"limit": 60, "window_seconds": 60},
    "POST:/api/renewals": {"limit": 60, "window_seconds": 60},
    # ---- outreach: draft creation is local, dispatch actually sends ----------
    "POST:/api/outreach-drafts/{prospect_id}": {"limit": 60, "window_seconds": 60},
    "POST:/api/outreach-drafts/{draft_id}/approve": {"limit": 30, "window_seconds": 60},
    # In live mode this talks to SMTP / the WhatsApp provider: cap it so a bug
    # cannot mail a prospect list twice over.
    "POST:/api/outreach-drafts/{draft_id}/dispatch": {"limit": 20, "window_seconds": 60},
    # ---- background work ----------------------------------------------------
    "POST:/api/jobs": {"limit": 60, "window_seconds": 60},
    # A retry re-runs queued work, so a loop could amplify into the worker.
    "POST:/api/jobs/{job_id}/retry": {"limit": 20, "window_seconds": 60},
    "POST:/api/jobs/{job_id}/cancel": {"limit": 30, "window_seconds": 60},
    # ---- operator / disk-heavy ---------------------------------------------
    "POST:/api/admin/backup": {"limit": 20, "window_seconds": 60},
    "POST:/api/admin/restore": {"limit": 20, "window_seconds": 60},
    "GET:/api/admin/readiness": {"limit": 300, "window_seconds": 60},
    # ---- inbound provider callbacks ----------------------------------------
    # HMAC-verified and delivered in batches (a payment run or an outreach
    # send fans out); the ceiling only bounds a flood, it never shapes traffic.
    "POST:/api/webhooks/outreach": {"limit": 300, "window_seconds": 60},
    "POST:/api/webhooks/payments": {"limit": 300, "window_seconds": 60},
    # ---- static shells and assets -------------------------------------------
    # One page load fetches a dozen asset files, and an uptime monitor polls the
    # shell; these are per-IP ceilings, not per-file ones.
    "GET:/": {"limit": 300, "window_seconds": 60},
    "GET:/app": {"limit": 300, "window_seconds": 60},
    "GET:/portal": {"limit": 300, "window_seconds": 60},
    "GET:/assets/{asset_path:path}": {"limit": 1000, "window_seconds": 60},
    # ---- health / probes ----------------------------------------------------
    "GET:/api/health": {"limit": 500, "window_seconds": 60},
    "GET:/health": {"limit": 500, "window_seconds": 60},
}

# Optional overrides layered *under* ``per_endpoint_rate_limits``. Left empty on
# purpose: the middleware applies DEFAULT_RATE_LIMIT when a path is not listed
# in either table, so an operator can pin one path here without restating the
# default for everything else.
rate_limit_config: dict[str, dict] = {}

# Ceiling for every path not listed above, per (method, path template, client
# IP). The routes that rely on it are the plain GET reads (list and detail),
# which are single-index SQLite lookups and are already bounded per client.
DEFAULT_RATE_LIMIT = {"limit": 1000, "window_seconds": 60}

#: One row per (method, route template): the compiled shape of that route.
RouteTemplate = tuple[str, str, "re.Pattern[str]"]

_route_param_re = re.compile(r"\{([^/{}]+)\}")


def _compile_route_template(template: str) -> "re.Pattern[str]":
    """Compile a route template into an anchored regex.

    ``/api/jobs/{job_id}/retry`` becomes ``/api/jobs/[^/]+/retry``. A plain
    parameter or a Starlette converter (``{id:int}``, ``{id:uuid}``) cannot span
    a slash, so both collapse to one segment: the limiter only needs to know
    which route a request addressed, and the router validates the value itself.
    The ``path`` converter (``/assets/{asset_path:path}``) *does* span slashes,
    so it is compiled greedily instead.
    """
    parts: list[str] = []
    position = 0
    for match in _route_param_re.finditer(template):
        parts.append(re.escape(template[position : match.start()]))
        spec = match.group(1)
        converter = spec.split(":", 1)[1] if ":" in spec else ""
        parts.append(".+" if converter == "path" else "[^/]+")
        position = match.end()
    parts.append(re.escape(template[position:]))
    return re.compile("".join(parts) + r"\Z")


def _build_route_templates(mounts: "Iterable[tuple[object, str]]") -> tuple[RouteTemplate, ...]:
    """Flatten the routers this factory mounts into the rows the limiter needs.

    Built from the routers passed to ``include_router`` rather than from
    ``app.router.routes``: FastAPI wraps every include in a private
    ``_IncludedRouter`` that exposes neither the leaf routes nor their prefix,
    and the limiter must resolve a template *before* routing has run (middleware
    sits above the router). Registration order is kept so the first template
    that matches is the one Starlette would have selected.
    """
    rows: list[RouteTemplate] = []
    for router, prefix in mounts:
        for route in getattr(router, "routes", ()):
            path = getattr(route, "path", None)
            if not path:
                continue
            template = f"{prefix}{path}" or "/"
            pattern = _compile_route_template(template)
            for method in sorted(getattr(route, "methods", ()) or ()):
                if method in ("HEAD", "OPTIONS"):
                    continue
                rows.append((method, template, pattern))
    return tuple(rows)


def _route_template(
    templates: tuple[RouteTemplate, ...], method: str, path: str
) -> str | None:
    """Return the route template a request addresses, or ``None`` if unrouted.

    An unrouted path (a 404, or a framework path such as ``/docs`` that is not
    mounted here) has no template; it is counted per concrete path below.
    """
    for candidate_method, template, pattern in templates:
        if candidate_method == method and pattern.match(path):
            return template
    return None


def _resolve_limit(
    method: str, path: str, template: str | None
) -> "tuple[str, dict]":
    """Pick the ceiling for a request and the key its counter is kept under.

    Precedence, documented so it cannot be ambiguous:

    1. an exact ``METHOD:/real/path`` key in ``per_endpoint_rate_limits``;
    2. the matching ``METHOD:/template`` key there;
    3. the same two lookups in ``rate_limit_config``;
    4. ``DEFAULT_RATE_LIMIT``.

    An exact key always beats the template that would also match it, so one
    path can be pinned without moving its siblings; for a static route the two
    keys are identical and the distinction is moot. The returned key path is
    the one the ceiling came from, so two requests governed by different
    entries never share a counter (which would apply two ceilings to one
    count).
    """
    exact = f"{method}:{path}"
    templated = f"{method}:{template}" if template else None
    for table in (per_endpoint_rate_limits, rate_limit_config):
        if exact in table:
            return path, table[exact]
        if templated is not None and templated in table:
            return template, table[templated]
    return template or path, DEFAULT_RATE_LIMIT


# Counters live in this process, so with ``--workers N`` each worker enforces
# the ceiling independently and the effective limit is N x the configured value.
# Run one worker, or move the counters to a shared store, before scaling out.
#
# A request that matches no route (a 404, or a scanner probing random paths) is
# counted in one shared bucket per client instead of one bucket per URL, so a
# path-scanning flood cannot grow this map with distinct strings.
UNROUTED_KEY_PATH = "<unrouted>"

# Hard ceiling on the map, so a hostile mix of client IPs or pinned exact keys
# still cannot grow it without bound. At the cap, expired windows are dropped
# first and then the oldest counter, so the newest traffic keeps its budget.
_RATE_LIMIT_MAX_KEYS = 10_000

_rate_limit_lock = threading.Lock()
# Format: { (method, key_path, ip): {"count": int, "first_seen": float} }
_rate_limit_counts: dict[tuple[str, str, str], dict] = {}


def _client_ip(request: Request) -> str:
    """Extract the client IP, respecting trusted proxies.

    Gets the IP from X-Forwarded-For when behind trusted proxies,
    otherwise falls back to the direct TCP peer address.
    """
    # Get trusted networks from app state (already parsed tuple)
    trusted_networks = getattr(request.app.state, "trusted_proxies", ())
    # Fallback to empty tuple if not set
    if not trusted_networks:
        # No trusted proxies: just return peer address
        return request.client.host if request.client else "unknown"

    # Get X-Forwarded-For when behind trusted proxies
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        forwarded_ips = [ip.strip() for ip in xff.split(",")]
        # Walk right to left, skipping trusted hops
        for rightmost in reversed(forwarded_ips):
            # Check if this IP is from a trusted proxy
            if rightmost in trusted_networks:
                continue  # This hop is a trusted proxy, skip it
            # Rightmost untrusted hop is the client IP
            return rightmost
    # Fallback: use the direct peer address
    return request.client.host if request.client else "unknown"


def _key(request: Request, method: str, path: str) -> tuple[str, str, str]:
    """Create a rate limit key from method, path, and client IP."""
    ip = _client_ip(request)
    return (method, path, ip)


def _evict_locked(now: float, window_seconds: float) -> None:
    """Make room in the counter map without ever growing past its cap.

    Called with ``_rate_limit_lock`` held, and only when the map is full, so
    the O(n) sweep costs nothing on the normal path. Expired windows go first
    (they no longer decide anything); if every window is still live the oldest
    counter is dropped, which bounds memory at the price of one client getting
    a fresh budget early.
    """
    expired = [
        key
        for key, entry in _rate_limit_counts.items()
        if now - entry["first_seen"] > window_seconds
    ]
    for key in expired:
        del _rate_limit_counts[key]
    if len(_rate_limit_counts) >= _RATE_LIMIT_MAX_KEYS:
        oldest = min(_rate_limit_counts, key=lambda key: _rate_limit_counts[key]["first_seen"])
        del _rate_limit_counts[oldest]


def _check_rate_limit(key: tuple[str, str, str], limit: int, window_seconds: float) -> tuple[bool, int | None]:
    """Check if the key is within rate limits.

    Returns (allowed, retry_after_seconds). If allowed, retry_after is None.
    If rate-limited, allowed is False and retry_after is seconds to wait.
    """
    with _rate_limit_lock:
        now = time.time()
        entry = _rate_limit_counts.get(key)

        if entry is None:
            if len(_rate_limit_counts) >= _RATE_LIMIT_MAX_KEYS:
                _evict_locked(now, window_seconds)
            entry = {"count": 0, "first_seen": now}
            _rate_limit_counts[key] = entry
        elif now - entry["first_seen"] > window_seconds:
            # Window reset: if we've passed the window, start fresh
            entry["count"] = 0
            entry["first_seen"] = now

        entry["count"] += 1

        if entry["count"] > limit:
            # Calculate time until the window resets
            time_since_start = now - entry["first_seen"]
            retry_after = max(1, int(math.ceil(window_seconds - time_since_start)))
            return False, retry_after

        return True, None


def _rate_limit_response(retry_after: int) -> JSONResponse:
    """Return a 429 response with Retry-After header."""
    return JSONResponse(
        status_code=429,
        content={"code": "too_many_requests", "message": "too many requests", "errors": []},
        headers={"Retry-After": str(retry_after)},
    )


def _reset_rate_limit_counts() -> None:
    """Reset all rate limit counters.

    Useful for test isolation: clears all (method, path, IP) counters
    so that rate limits do not accumulate across test functions.
    """
    with _rate_limit_lock:
        _rate_limit_counts.clear()


def create_app(settings: Settings | None = None) -> FastAPI:
    if settings is None:
        settings = load_settings()

    logger.info(
        "Initializing Media House API",
        database_path=os.path.basename(settings.database_path),
        auth_database_path=os.path.basename(settings.auth_database_path),
        production_mode=settings.production_mode,
        cors_origins=settings.cors_origins,
    )

    store = MediaHouseStore(settings.database_path)
    auth = AuthStore(settings.auth_database_path)
    jobs = JobStore(settings.jobs_database_path)
    _ensure_admin(auth, settings)

    app = FastAPI(title="Media House API", version="0.1.0")

    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        """Per-endpoint rate limiting middleware.

        Enforces configurable limits per (method, path template, IP). Returns
        429 with Retry-After when the limit is exceeded. Limits are resolved by
        ``_resolve_limit``: exact path, then route template, then the default.

        The counters are per process, so the effective ceiling multiplies by
        the uvicorn worker count; this deployment runs one worker.

        The middleware is registered after the request-id middleware so the ID
        is available on rate-limit responses, but before the no-store and
        security-headers middleware so it can short-circuit before extra processing.
        """
        method = request.method
        clean_path = request.url.path

        # Resolve the concrete path to the route template it addresses, so
        # /api/jobs/41/retry and /api/jobs/42/retry share one budget instead of
        # each id getting a fresh counter.
        template = _route_template(request.app.state.rate_limit_templates, method, clean_path)
        limit_path, config = _resolve_limit(method, clean_path, template)
        limit = config["limit"]
        window_seconds = config["window_seconds"]

        # A request that matches no route is counted in one shared bucket, so a
        # flood of distinct 404 paths costs a single counter rather than a
        # counter per guessed URL.
        if template is None:
            limit_path = UNROUTED_KEY_PATH

        # Counter key is the path the ceiling came from: the template for a
        # templated rule (so every id shares one budget) or the concrete path.
        key = _key(request, method, limit_path)
        allowed, retry_after = _check_rate_limit(key, limit, window_seconds)

        if not allowed:
            return _rate_limit_response(retry_after)

        # Continue processing
        response = await call_next(request)
        return response

    @app.middleware("http")
    async def no_store_auth(request: Request, call_next):
        """Never let a shared cache retain an authentication response."""
        response = await call_next(request)
        if request.url.path.startswith(f"{settings.api_prefix}/auth"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        """Attach a correlation ID to every response and to that request's logs.

        Declared last, which makes it the outermost user middleware, so it also
        covers responses the others produce (a 429 from the rate limiter, error
        envelopes, CORS preflights).
        """
        request_id = request_id_state.set_id(request.headers.get(request_id_state.HEADER))
        # Stashed on the request too: a 500 is answered by the app's outermost
        # error middleware, after this middleware has already cleared the
        # context variable.
        request.state.request_id = request_id
        try:
            response = await call_next(request)
        finally:
            request_id_state.reset()
        response.headers[request_id_state.HEADER] = request_id
        return response

    app.state.store = store
    app.state.auth = auth
    app.state.jobs = jobs
    app.state.settings = settings
    # Parsed once so a bad entry fails startup instead of every request.
    app.state.trusted_proxies = parse_trusted_proxies(settings.trusted_proxies)
    # Sign-in throttles stored in the auth database, so counters survive a
    # restart and every worker sees the same state.
    app.state.login_email_throttle = build_email_throttle(settings.auth_database_path)
    app.state.login_ip_throttle = build_ip_throttle(settings.auth_database_path)

    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()] or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
    )

    # ``(router, prefix, tags)``: the single list the app mounts and the
    # limiter flattens into route templates, so the two cannot drift apart.
    mounts = [
        (root_router.router, "", ["core"]),
        (health_router.router, settings.api_prefix, ["core"]),
        # Bare /health for platform probes; delegates to the same handler.
        (health_router.root_router, "", ["core"]),
        (auth_router.router, settings.api_prefix, ["auth"]),
        (companies_router.router, settings.api_prefix, ["companies"]),
        (prospects_router.router, settings.api_prefix, ["prospects"]),
        (outreach_router.router, settings.api_prefix, ["outreach"]),
        (business_router.router, settings.api_prefix, ["business"]),
        (audit_router.router, settings.api_prefix, ["audit"]),
        (leads_import_router.router, settings.api_prefix, ["leads"]),
        (requirements_router.router, settings.api_prefix, ["requirements"]),
        (meetings_router.router, settings.api_prefix, ["meetings"]),
        (proposals_router.router, settings.api_prefix, ["proposals"]),
        (invoices_router.router, settings.api_prefix, ["invoices"]),
        (portal_router.router, settings.api_prefix, ["portal"]),
        (analytics_router.router, settings.api_prefix, ["analytics"]),
        (support_router.router, settings.api_prefix, ["support"]),
        (renewals_router.router, settings.api_prefix, ["renewals"]),
        (jobs_router.router, settings.api_prefix, ["jobs"]),
        (webhooks_router.router, settings.api_prefix, ["webhooks"]),
        (admin_router.router, settings.api_prefix, ["admin"]),
        (static_router, "", []),
    ]
    for router, prefix, tags in mounts:
        app.include_router(router, prefix=prefix, tags=tags)
    # Immutable lookup table the middleware reads before routing runs.
    app.state.rate_limit_templates = _build_route_templates(
        (router, prefix) for router, prefix, _tags in mounts
    )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        """Answer an unexpected failure in the same envelope as every other error.

        Registered so the response still carries the request ID and a log line
        names it: Starlette builds its own plain 500 outside this app's
        middleware, where the correlation ID would otherwise be lost.
        """
        request_id = getattr(request.state, "request_id", None)
        # Re-bind the ID so this line uses the same prefix as every other line
        # for the request; this handler runs after the middleware cleared it.
        if request_id:
            request_id_state.set_id(request_id)
        try:
            logger.error(
                "request failed",
                exc=exc,
                method=request.method,
                path=request.url.path,
            )
        finally:
            request_id_state.reset()
        return JSONResponse(
            status_code=500,
            content={
                "code": "internal_error",
                "message": "an unexpected error occurred",
                "errors": [],
                "request_id": request_id,
            },
            headers={request_id_state.HEADER: request_id} if request_id else None,
        )

    @app.exception_handler(ValidationError)
    async def _validation_exception_handler(request: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"code": "validation_error", "message": str(exc), "errors": exc.errors},
        )

    return app


def create_app_for_prod() -> FastAPI:
    """Create the application after validating production configuration.

    Production startup fails closed: it rejects the development default
    secret key, a wildcard CORS origin list and a missing admin password
    before the application is built. ``create_app`` keeps the same behaviour
    for development and tests, where these defaults are intentional.
    """
    production = load_production_settings()
    logger.info(
        "Starting Media House API in production mode",
        database_path=os.path.basename(production.database_path),
        auth_database_path=os.path.basename(production.auth_database_path),
        production_mode=production.production_mode,
        cors_origins=production.cors_origins,
    )
    # Build from the validated settings so production mode is what runs.
    return create_app(production)


def _ensure_admin(auth: AuthStore, settings: Settings) -> None:
    """Provision ``admin@local`` from the configured password.

    An existing account is left untouched, so a restart never overwrites
    credentials that were already set. The password comes from the resolved
    setting that ``validate_prod_settings`` checks, so startup cannot bootstrap
    a different value than the one validated. Production refuses to create the
    account without it; development falls back to a generated password that is
    never logged.
    """
    if auth.get_user_by_email("admin@local") is not None:
        return

    password = settings.admin_password
    if not password:
        if settings.production_mode:
            raise ValidationError(
                f"{settings.admin_password_env} must be set in production mode; "
                "the bootstrap administrator cannot be provisioned without it."
            )
        print(
            f"[media_house_api] {settings.admin_password_env} is not set; created "
            "admin@local with a generated password. Set the variable and delete the "
            "auth database to choose your own.",
            file=sys.stderr,
        )
        password = secrets.token_urlsafe(18)

    # A configured password must satisfy the same policy as every other way of
    # setting one; otherwise the bootstrap account could ship with a credential
    # the API itself would reject.
    policy_error = password_policy_error(password)
    if policy_error is not None:
        raise ValidationError(
            f"{settings.admin_password_env} does not meet the password policy "
            f"({policy_error}); the bootstrap administrator was not created."
        )

    auth.create_user(
        email="admin@local", password=password, name="Admin", role="admin", company_id=None
    )


def main() -> None:
    import uvicorn

    uvicorn.run(create_app_for_prod, host="127.0.0.1", port=8000, factory=True)


if __name__ == "__main__":
    main()
