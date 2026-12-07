"""Runtime settings for the Media House API.

Settings are read from environment variables so the same artifact can run
locally, in staging, or behind a process manager. Secrets are never read from
``.env`` files automatically - the operator must export them or configure the
process manager.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace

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

    backups_dir: str = ".media_house/backups"
    """Directory the backup/restore API may read and write. A request names a
    file inside it; paths escaping it are refused, so an HTTP caller cannot
    reach the rest of the host filesystem.
    """

    backup_max_age_hours: int = 48
    """How old the newest snapshot may be before readiness reports it stale.

    Readiness reports the age either way; this only decides the ``stale`` flag,
    so an operator can be warned well before a backup is actually needed.
    """

    secret_key: str = "dev-only-change-me-before-prod"
    """Cryptographic secret used for session/token signing. Rotate out of band.
    """

    cors_origins: str = "127.0.0.1"
    """Comma-separated allowed origins. ``127.0.0.1`` is dev-only; override with MEDIA_HOUSE_CORS_ORIGINS for production.
    """

    trusted_proxies: str = ""
    """Comma-separated proxy IPs/CIDRs whose ``X-Forwarded-For`` is honoured.
    Empty means the header is never trusted and the TCP peer is the client.
    """

    api_prefix: str = "/api"
    """Mount prefix for every API router."""

    admin_password_env: str = "MEDIA_HOUSE_ADMIN_PASSWORD"
    """Env var that gates the bootstrap admin account. Off by default.
    """

    admin_password: str = ""
    """Value of admin_password_env. Empty means no bootstrap admin is created.
    In production mode this must be set; an unset value fails startup.
    """

    production_mode: bool = False
    """If True, startup validates that the deployment is not running with
    development defaults or a silently generated administrator password.
    """

    max_csv_bytes: int = 1024 * 1024

    outreach_mode: str = "dry_run"
    """``dry_run`` (default) or ``live``. Anything except ``live`` never sends.
    """

    smtp_host: str = ""
    """SMTP relay host used by the live email adapter. Empty disables it.
    """

    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    """Envelope From address for live email delivery.
    """

    smtp_use_tls: bool = True
    """Start TLS on the SMTP connection. Enabled unless explicitly disabled.
    """

    outreach_webhook_url: str = ""
    """Provider webhook URL for WhatsApp/voice delivery in live mode.
    """

    outreach_webhook_secret: str = ""
    """Shared secret used to sign outbound provider webhook payloads.
    """

    webhook_secret: str = ""
    """HMAC secret for ``POST /api/webhooks/outreach``. Empty fails closed.
    """

    payment_webhook_secret: str = ""
    """HMAC secret for ``POST /api/webhooks/payments``. Empty fails closed.
    """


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
        if not settings.webhook_secret:
            raise ValidationError(
                "MEDIA_HOUSE_WEBHOOK_SECRET must be set in production mode; "
                "it is not set here. Set the variable and restart."
            )
        if not settings.payment_webhook_secret:
            raise ValidationError(
                "MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET must be set in production mode; "
                "it is not set here. Set the variable and restart."
            )


def _positive_hours(name: str, default: int) -> int:
    """Read a whole number of hours, refusing a value that makes no sense.

    Zero would mark every snapshot stale the moment it is taken, and a
    non-numeric value would otherwise escape as a bare ``ValueError`` from
    ``load_settings`` without naming the variable that was wrong.
    """
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ValidationError(
            f"{name} must be a whole number of hours, got {raw!r}"
        ) from None
    if value <= 0:
        raise ValidationError(f"{name} must be greater than zero, got {value}")
    return value


def load_production_settings() -> Settings:
    """Load the environment and validate it as production startup does.

    Every field is carried over from :func:`load_settings`; only
    ``production_mode`` changes. Rebuilding a partial ``Settings`` here would
    silently drop the job/backup paths, the trusted proxies and the webhook and
    SMTP secrets, so validation would reject a correctly configured install and
    outreach would quietly run in ``dry_run`` behind the production factory.

    Raises ``ValidationError`` naming the offending variable when the
    configuration is not safe to run in production. Used by the API factory and
    by the job worker, so both fail closed on the same configuration.
    """
    production = replace(load_settings(), production_mode=True)
    validate_prod_settings(production)
    return production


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
        backups_dir=os.environ.get("MEDIA_HOUSE_BACKUPS_DIR", ".media_house/backups"),
        backup_max_age_hours=_positive_hours("MEDIA_HOUSE_BACKUP_MAX_AGE_HOURS", 48),
        cors_origins=os.environ.get("MEDIA_HOUSE_CORS_ORIGINS", "127.0.0.1"),
        trusted_proxies=os.environ.get("MEDIA_HOUSE_TRUSTED_PROXIES", ""),
        api_prefix=os.environ.get("MEDIA_HOUSE_API_PREFIX", "/api"),
        admin_password_env="MEDIA_HOUSE_ADMIN_PASSWORD",
        admin_password=os.environ.get("MEDIA_HOUSE_ADMIN_PASSWORD", ""),
        outreach_mode=os.environ.get("MEDIA_HOUSE_OUTREACH_MODE", "dry_run"),
        smtp_host=os.environ.get("MEDIA_HOUSE_SMTP_HOST", ""),
        smtp_port=int(os.environ.get("MEDIA_HOUSE_SMTP_PORT", "587")),
        smtp_username=os.environ.get("MEDIA_HOUSE_SMTP_USERNAME", ""),
        smtp_password=os.environ.get("MEDIA_HOUSE_SMTP_PASSWORD", ""),
        smtp_from=os.environ.get("MEDIA_HOUSE_SMTP_FROM", ""),
        smtp_use_tls=os.environ.get("MEDIA_HOUSE_SMTP_USE_TLS", "true").strip().lower()
        not in {"0", "false", "no", "off"},
        outreach_webhook_url=os.environ.get("MEDIA_HOUSE_OUTREACH_WEBHOOK_URL", ""),
        outreach_webhook_secret=os.environ.get("MEDIA_HOUSE_OUTREACH_WEBHOOK_SECRET", ""),
        webhook_secret=os.environ.get("MEDIA_HOUSE_WEBHOOK_SECRET", ""),
        payment_webhook_secret=os.environ.get("MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET", ""),
    )