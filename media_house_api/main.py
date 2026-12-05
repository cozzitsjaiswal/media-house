"""FastAPI application factory for the Media House API.

``create_app(settings=...)`` builds a fully configured ASGI app. It is also the
entry point for tests so each test can run against an isolated SQLite file.

The app depends on two stores:
  * ``MediaHouseStore`` (CRM/pipeline) - passed ``settings.database_path``
  * ``AuthStore`` (users/sessions)     - passed ``settings.auth_database_path``
"""

from __future__ import annotations

import os
import secrets
import sys

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from media_house.store import MediaHouseStore

from media_house.errors import ValidationError
from fastapi.requests import Request
from fastapi.responses import JSONResponse

from .config import Settings, load_settings, validate_prod_settings
from .db import AuthStore
from .jobs import JobStore
from .exceptions import ApiError
from .logging import logger
from . import request_id as request_id_state
from .net import parse_trusted_proxies
from .security import password_policy_error
from .throttle import build_email_throttle, build_ip_throttle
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
    async def request_id_middleware(request: Request, call_next):
        """Attach a correlation ID to every response and to that request's logs.

        Registered before the other middleware so it also covers responses they
        produce, including error envelopes and CORS preflights.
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

    @app.middleware("http")
    async def no_store_auth(request: Request, call_next):
        """Never let a shared cache retain an authentication response."""
        response = await call_next(request)
        if request.url.path.startswith(f"{settings.api_prefix}/auth"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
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

    app.include_router(root_router.router, tags=["core"])
    app.include_router(health_router.router, prefix=settings.api_prefix, tags=["core"])
    app.include_router(auth_router.router, prefix=settings.api_prefix, tags=["auth"])
    app.include_router(companies_router.router, prefix=settings.api_prefix, tags=["companies"])
    app.include_router(prospects_router.router, prefix=settings.api_prefix, tags=["prospects"])
    app.include_router(outreach_router.router, prefix=settings.api_prefix, tags=["outreach"])
    app.include_router(business_router.router, prefix=settings.api_prefix, tags=["business"])
    app.include_router(audit_router.router, prefix=settings.api_prefix, tags=["audit"])
    app.include_router(leads_import_router.router, prefix=settings.api_prefix, tags=["leads"])
    app.include_router(requirements_router.router, prefix=settings.api_prefix, tags=["requirements"])
    app.include_router(meetings_router.router, prefix=settings.api_prefix, tags=["meetings"])
    app.include_router(proposals_router.router, prefix=settings.api_prefix, tags=["proposals"])
    app.include_router(invoices_router.router, prefix=settings.api_prefix, tags=["invoices"])
    app.include_router(portal_router.router, prefix=settings.api_prefix, tags=["portal"])
    app.include_router(analytics_router.router, prefix=settings.api_prefix, tags=["analytics"])
    app.include_router(support_router.router, prefix=settings.api_prefix, tags=["support"])
    app.include_router(renewals_router.router, prefix=settings.api_prefix, tags=["renewals"])
    app.include_router(jobs_router.router, prefix=settings.api_prefix, tags=["jobs"])
    app.include_router(webhooks_router.router, prefix=settings.api_prefix, tags=["webhooks"])
    app.include_router(admin_router.router, prefix=settings.api_prefix, tags=["admin"])
    app.include_router(static_router)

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
    settings = load_settings()
    production = _production_settings(settings)
    validate_prod_settings(production)
    logger.info(
        "Starting Media House API in production mode",
        database_path=os.path.basename(production.database_path),
        auth_database_path=os.path.basename(production.auth_database_path),
        production_mode=production.production_mode,
        cors_origins=production.cors_origins,
    )
    # Build from the validated settings so production mode is what runs.
    return create_app(production)


def _production_settings(settings: Settings) -> Settings:
    """Return a production-scoped copy of the loaded settings.

    ``load_settings`` is caller-friendly and defaults to development-mode
    values; this helper marks a copy that must be validated by
    ``validate_prod_settings`` before the server starts. ``Settings`` is
    frozen, so a new instance is returned rather than mutating the caller's
    object.
    """
    return Settings(
        database_path=settings.database_path,
        auth_database_path=settings.auth_database_path,
        secret_key=settings.secret_key,
        cors_origins=settings.cors_origins,
        api_prefix=settings.api_prefix,
        admin_password_env=settings.admin_password_env,
        admin_password=settings.admin_password,
        production_mode=True,
    )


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
