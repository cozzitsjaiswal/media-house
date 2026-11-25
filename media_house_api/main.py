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
from .exceptions import ApiError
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
    health as health_router,
    root as root_router,
)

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
    _ensure_admin(auth, settings)

    app = FastAPI(title="Media House API", version="0.1.0")

    app.state.store = store
    app.state.auth = auth
    app.state.settings = settings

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
    # Build the app from the validated production settings so the runtime
    # actually reflects production mode rather than the loaded defaults.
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


def _ensure_admin(auth: AuthStore, settings: Settings) -> str | None:
    """Provision the bootstrap administrator from the configured password.

    An existing ``admin@local`` account is left untouched, so a restart never
    overwrites credentials that have already been set.

    Otherwise the account is created from ``settings.admin_password``, which
    ``load_settings`` populates from ``settings.admin_password_env``. Reading the
    already-resolved setting keeps startup consistent with
    ``validate_prod_settings``, which checks the same value. In production mode
    that value is required: there is no other way to obtain a working
    credential, so bootstrap creation is refused rather than leaving an
    administrator with a password nobody knows. Development keeps a usable
    fallback, and the generated value is never written to stdout or stderr.
    """
    if auth.get_user_by_email("admin@local") is not None:
        return None

    password = settings.admin_password
    if not password:
        if settings.production_mode:
            raise ValidationError(
                f"{settings.admin_password_env} must be set in production mode; "
                "the bootstrap administrator cannot be provisioned without it."
            )
        print(
            "[media_house_api] "
            f"{settings.admin_password_env} is not set; a local admin account "
            "(admin@local) was created with a generated password. Set "
            f"{settings.admin_password_env} in the environment to supply a "
            "known password. The generated value is not logged, so set the "
            "variable and delete the auth database to choose your own.",
            file=sys.stderr,
        )
        password = secrets.token_urlsafe(18)

    auth.create_user(
        email="admin@local", password=password, name="Admin", role="admin", company_id=None
    )
    return password


def main() -> None:
    import uvicorn

    uvicorn.run(create_app_for_prod, host="127.0.0.1", port=8000, factory=True)


if __name__ == "__main__":
    main()