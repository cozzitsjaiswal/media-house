"""Health and core endpoints."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from media_house.install_backup import newest_snapshot
from media_house.probe import WriteProbe
from media_house.store import MediaHouseStore

from ..config import Settings
from ..db import AuthStore
from ..deps import (
    admin_only,
    get_auth,
    get_current_user,
    get_jobs,
    get_settings,
    get_store,
    viewer_or_above,
)
from ..exceptions import bad_request
from ..jobs import JobStore

router = APIRouter()


@router.get("/health", status_code=200)
def health(*, db_path: str = "") -> dict:
    return {
        "service": "Media House API",
        "status": "ok",
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "database": db_path or "configured",
    }


# Root-path alias so platform probes (load balancers, fly.io checks) can hit
# /health without the /api prefix. It delegates to the same handler so the
# payload can never drift from the prefixed route.
root_router = APIRouter()


@root_router.get("/health", status_code=200)
def health_root(*, db_path: str = "") -> dict:
    """Root-path alias of :func:`health` for probes that expect a bare path."""
    return health(db_path=db_path)


def _database_check(probe: WriteProbe, path: str) -> dict:
    """The shape every probed database reports, so the three agree."""
    return {**asdict(probe), "path": path}


def _backup_check(backups_dir: str, max_age_hours: int) -> dict:
    """Report how old the newest restorable snapshot is and whether it is stale.

    A backup nobody takes is the failure that only shows up on the day it is
    needed, so its age belongs next to the live checks. It is reported, not
    gated: being due for a backup says nothing about whether this process can
    serve requests, and a 503 would take a working install out of rotation over
    a housekeeping task. An alerting rule reads ``stale`` or ``age_seconds``.
    """
    max_age_seconds = max_age_hours * 3600
    newest = newest_snapshot(backups_dir)
    name, age = newest if newest is not None else (None, None)
    if age is None:
        # No snapshot at all is stale: the only backup you can restore is one
        # that exists, so a null age is the worst case rather than an unknown.
        stale = True
    else:
        # A clock that steps backwards leaves a future mtime; report that as
        # new rather than as a negative age no alerting rule expects.
        age = max(0, round(age))
        stale = age > max_age_seconds
    return {
        # The directory is reported so a null snapshot is not ambiguous: it can
        # tell "nothing backed up" from "configured to watch the wrong place".
        "backups_dir": backups_dir,
        "snapshot": name,
        "age_seconds": age,
        "max_age_seconds": max_age_seconds,
        "stale": stale,
    }


@router.get("/admin/readiness")
def readiness(
    current: dict = Depends(admin_only()),
    store: MediaHouseStore = Depends(get_store),
    auth: AuthStore = Depends(get_auth),
    jobs: JobStore = Depends(get_jobs),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    """Report whether this install can actually do its work right now.

    ``ready`` covers the two databases every request depends on: the CRM file
    and the identity file. A read-only ``auth.sqlite3`` still serves reads while
    nobody can sign in, so it fails readiness just like a read-only CRM file.

    The queue file is probed and reported, but it does not decide ``ready``: a
    queue that refuses writes stops dispatching and background work, while
    signing in and working the CRM still succeed, so taking the whole install
    out of service would break more than it protects. ``checks.jobs_database``
    carries that state for an operator. ``checks.job_queue`` is informational,
    since a growing queue is a warning rather than an outage, and a queue too
    damaged to count is reported in place rather than raised as a 500.

    A database another writer is holding the lock on is *ready*: ``SQLITE_BUSY``
    means "retry", not "broken". Reporting 503 there would pull a healthy,
    merely busy instance out of rotation exactly when traffic peaks, turning
    readiness into the outage. Contention is reported in ``contended`` instead,
    so the state is visible without being fatal.

    Administrator-only: queue depth and the paths to the databases are
    operational detail, not something any signed-in viewer should see.
    """
    store_probe = store.write_probe()
    auth_probe = auth.write_probe()
    checks = {
        "database": _database_check(store_probe, settings.database_path),
        "auth_database": _database_check(auth_probe, settings.auth_database_path),
        "jobs_database": _database_check(jobs.write_probe(), settings.jobs_database_path),
    }
    try:
        checks["job_queue"] = jobs.queue_stats()
    except sqlite3.Error as exc:
        # A queue file too damaged to count is reported here, not raised: an
        # unreadable queue is a degraded install, not a failed readiness probe.
        checks["job_queue"] = {"error": str(exc)}
    checks["backup"] = _backup_check(
        settings.backups_dir, settings.backup_max_age_hours
    )
    # The queue is reported but not required: see the docstring.
    ready = store_probe.writable and auth_probe.writable
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "service": "Media House API",
            "status": "ready" if ready else "not_ready",
            "ready": ready,
            "checks": checks,
            "time": datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
        },
    )
