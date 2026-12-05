"""Install-wide administrative maintenance endpoints.

A snapshot contains every tenant's rows, so only the unscoped administrator may
use these: a company-scoped administrator is refused.

The endpoints wrap the store's existing ``backup``/``restore`` methods. Request
paths are confined to ``settings.backups_dir``: a value that resolves outside it
is refused, so an HTTP caller cannot read or write the rest of the host
filesystem. A restore writes a NEW file and never overwrites an existing one, so
an API call cannot clobber the live database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from media_house import install_backup
from media_house.errors import NotFoundError, SelfBackupError, ValidationError
from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import admin_only, company_scope, get_settings, get_store
from ..exceptions import bad_request, forbidden, not_found

router = APIRouter()


class BackupRequest(BaseModel):
    destination: str
    # ``install`` captures all three databases, which is what a restore needs
    # to bring back a working system; ``crm`` keeps the older CRM-only copy.
    scope: str = "install"


class RestoreRequest(BaseModel):
    source: str
    destination: str


def _owner_only(current: dict) -> None:
    """Refuse a company-scoped administrator: a snapshot spans every tenant."""
    if company_scope(current) is not None:
        raise forbidden(
            "cross_tenant_scope",
            "backup and restore are install-wide; a company-scoped "
            "administrator may not read or replace other tenants' data",
        )


def _inside_backups_dir(value: str, backups_dir: str, field: str) -> str:
    """Resolve a request path and refuse anything outside ``backups_dir``.

    ``Path.resolve`` follows symlinks and normalises ``..`` before the check, so
    a traversal (``../../etc/passwd``), an absolute path elsewhere, and a
    symlink planted in the directory that points outside it are all rejected by
    the same comparison.
    """
    if not value.strip():
        raise bad_request("invalid_path", f"{field} must not be empty")
    root = Path(backups_dir).expanduser().resolve()
    # An absolute path is taken as given and checked below; a relative one is
    # anchored at the backups directory first.
    anchored = Path(value).expanduser()
    try:
        candidate = (anchored if anchored.is_absolute() else root / anchored).resolve()
    except (OSError, RuntimeError):
        # A symlink loop or an unresolvable path cannot be contained.
        raise bad_request("invalid_path", f"{field} could not be resolved") from None
    if candidate == root or root not in candidate.parents:
        raise bad_request(
            "path_outside_backups_dir",
            f"{field} must name a file inside the backups directory ({root})",
        )
    return str(candidate)


@router.post("/admin/backup", status_code=201)
def create_backup(
    payload: BackupRequest,
    current: dict = Depends(admin_only()),
    store: MediaHouseStore = Depends(get_store),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Write a snapshot of the whole install inside the backups directory.

    The default scope captures the CRM, identity and job-queue databases: a
    CRM-only copy restores into an install nobody can sign in to and whose
    queued work is gone, so the smaller scope is opt-in for a targeted copy.
    """
    _owner_only(current)
    destination = _inside_backups_dir(
        payload.destination, settings.backups_dir, "destination"
    )
    Path(settings.backups_dir).expanduser().mkdir(parents=True, exist_ok=True)
    if payload.scope == "crm":
        try:
            return store.backup(destination)
        except SelfBackupError as exc:
            raise bad_request("self_backup", str(exc)) from None
    if payload.scope != "install":
        raise bad_request(
            "invalid_scope", "scope must be 'install' (all databases) or 'crm'"
        )
    try:
        return install_backup.backup_install(
            {
                "crm": settings.database_path,
                "auth": settings.auth_database_path,
                "jobs": settings.jobs_database_path,
            },
            destination,
        )
    except ValidationError as exc:
        raise bad_request("invalid_backup", str(exc)) from None


@router.post("/admin/restore", status_code=201)
def restore_backup(
    payload: RestoreRequest,
    current: dict = Depends(admin_only()),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Restore a snapshot from the backups directory into a new directory there.

    An install snapshot restores all three databases together, so the promoted
    install has its identities and queue as well as its CRM rows. A CRM-only
    snapshot (the older single-file format) still restores as one file.

    The restore writes new files, so the live connection is neither closed nor
    repointed while requests are in flight. Promoting the restored files stays
    an explicit operator step: point the ``MEDIA_HOUSE_*_DB`` variables at them
    and restart.
    """
    _owner_only(current)
    source = _inside_backups_dir(payload.source, settings.backups_dir, "source")
    destination = _inside_backups_dir(
        payload.destination, settings.backups_dir, "destination"
    )
    if Path(source).is_dir():
        try:
            return install_backup.restore_install(source, destination)
        except NotFoundError:
            raise not_found("backup_not_found", "backup not found") from None
        except ValidationError as exc:
            raise bad_request("invalid_restore", str(exc)) from None
    with MediaHouseStore(":memory:") as scratch:
        try:
            return scratch.restore(source, destination=destination)
        except NotFoundError:
            raise not_found("backup_not_found", "backup not found") from None
        except ValidationError as exc:
            raise bad_request("invalid_restore", str(exc)) from None
