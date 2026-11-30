"""Runtime settings for the Media House API.

Settings are read from environment variables so the same artifact can run
locally, in staging, or behind a process manager. Secrets are never read from
``.env`` files automatically - the operator must export them or configure the
process manager.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from media_house.errors import ValidationError


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the Media House API.

    ``database_path`` and ``auth_database_path`` are positional-only required
    values. Every other field has a development-oriented default and is only
    overridden through environment variables.
    """

    database_path: str
    """Path to the CRM SQLite database (todo-plan / MediaHouseStore)."""

    auth_database_path: str
    """Path to the authentication SQLite database (users/sessions)."""

    jobs_database_path: str = ".media_house/jobs.sqlite3"
    """Path to the durable SQLite job queue (Phase 2 autonomous workflows)."""

    secret_key: str = "dev-only-change-me-before-prod"
    """Cryptographic secret used for session/token signing. Rotate out of band."""

    cors_origins: str = "*"
    """Comma-separated allowed origins. ``*`` is dev-only."""

    trusted_proxies: str = ""
    """Comma-separated proxy IPs/CIDRs whose ``X-Forwarded-For`` is honoured.
    Empty means the header is never trusted and the TCP peer is the client."""

    api_prefix: str = "/api"
    """Mount prefix for every API router."""

    admin_password_env: str = "MEDIA_HOUSE_ADMIN_PASSWORD"
    """Env var that gates the bootstrap admin account. Off by default."""

    admin_password: str = ""
    """Value of admin_password_env. Empty means no bootstrap admin is created.
    In production mode this must be set; an unset value fails startup."""

    production_mode: bool = False
    """If True, startup validates that the deployment is not running with
    development defaults or a silently generated administrator password."""

    max_csv_bytes: int = 1024 * 1024


def validate_prod_settings(settings: Settings) -> None:
    """Fail-fast validation for production mode.

    Raises ``ValidationError`` with a clear message when the deployment
    configuration is unsafe. Messages name the config key but never expose
    secret values.
    """
    if settings.production_mode:
        if settings.secret_key == "dev-only-change-me-before-prod":
            raise ValidationError(
                "MEDIA_HOUSE_SECRET_KEY is set to the development default; "
                "provide a strong, rotated key before starting in production mode."
            )
        if settings.cors_origins == "*":
            raise ValidationError(
                "MEDIA_HOUSE_CORS_ORIGINS must be an explicit allowlist of "
                "origin URLs in production mode; wildcard is rejected."
            )
        if not settings.admin_password:
            raise ValidationError(
                "MEDIA_HOUSE_ADMIN_PASSWORD must be set in production mode; "
                "it is not set here. Set the variable and restart."
            )


def load_settings() -> Settings:
    return Settings(
        secret_key=os.environ.get(
            "MEDIA_HOUSE_SECRET_KEY", "dev-only-change-me-before-prod"
        ),
        database_path=os.environ.get("MEDIA_HOUSE_DB", ".media_house/media_house.sqlite3"),
        auth_database_path=os.environ.get(
            "MEDIA_HOUSE_AUTH_DB", ".media_house/auth.sqlite3"
        ),
        jobs_database_path=os.environ.get(
            "MEDIA_HOUSE_JOBS_DB", ".media_house/jobs.sqlite3"
        ),
        cors_origins=os.environ.get("MEDIA_HOUSE_CORS_ORIGINS", "*"),
        trusted_proxies=os.environ.get("MEDIA_HOUSE_TRUSTED_PROXIES", ""),
        api_prefix=os.environ.get("MEDIA_HOUSE_API_PREFIX", "/api"),
        admin_password_env="MEDIA_HOUSE_ADMIN_PASSWORD",
        admin_password=os.environ.get("MEDIA_HOUSE_ADMIN_PASSWORD", ""),
    )
