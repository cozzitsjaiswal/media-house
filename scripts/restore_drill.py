#!/usr/bin/env python3
"""Backup/restore drill: snapshot a store, restore it, verify it, boot the API.

The check an operator would run before a pilot, automated so CI runs it on every
push. Nothing outside a temporary directory is touched.

Steps:
  1. Build a source install: a CRM store with known rows, an identity database
     with a real account, and a job queue with a queued job.
  2. Take an install snapshot and confirm every component is present.
  3. Restore into a NEW directory, run ``PRAGMA integrity_check`` on each file
     and prove the seeded rows came back.
  4. Boot the real app (``create_app``) against the restored files, sign in with
     the account that only exists in the restored auth database, and read the
     seeded company back over HTTP. A CRM-only snapshot fails here, which is
     exactly the failure this drill exists to catch.
  5. Prove the failure modes: an existing destination is refused, a missing
     snapshot fails closed, and an incomplete snapshot is refused.

Usage (from the repository root):

    uv run --group dev python scripts/restore_drill.py

Exits non-zero on the first failed check.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from media_house import install_backup
from media_house.errors import NotFoundError, ValidationError
from media_house.store import MediaHouseStore
from media_house_api.config import Settings
from media_house_api.db import AuthStore
from media_house_api.jobs import JobStore
from media_house_api.main import create_app

ADMIN_EMAIL = "drill@local"
ADMIN_PASSWORD = "drill-admin-pass-1"
COMPANY_NAME = "DrillCo"


class DrillError(Exception):
    """A drill check failed."""


def check(condition: bool, label: str, detail: str = "") -> None:
    if not condition:
        raise DrillError(f"{label}{f': {detail}' if detail else ''}")
    print(f"  ok  {label}")


def build_source_install(directory: Path) -> dict[str, Path]:
    """Create the three databases a working install needs, with known rows."""
    crm = directory / "crm.sqlite3"
    auth = directory / "auth.sqlite3"
    jobs = directory / "jobs.sqlite3"

    with MediaHouseStore(crm) as store:
        store.create_company(
            name=COMPANY_NAME, region="Maharashtra", industry="industrial-services"
        )

    # A real account in the identity database. If the snapshot omits this file,
    # the restored install cannot be signed into at all.
    auth_store = AuthStore(str(auth))
    try:
        auth_store.create_user(
            email=ADMIN_EMAIL,
            password=ADMIN_PASSWORD,
            name="Drill Admin",
            role="admin",
            company_id=None,
        )
    finally:
        auth_store.connection.close()

    queue = JobStore(str(jobs))
    try:
        queue.create_job(
            company_id=None,
            job_type="prune_audit_logs",
            payload={"before": "2026-01-01T00:00:00Z"},
        )
    finally:
        queue.close()

    return {"crm": crm, "auth": auth, "jobs": jobs}


def take_snapshot(sources: dict[str, Path], snapshot: Path) -> None:
    summary = install_backup.backup_install(sources, snapshot)
    check(snapshot.is_dir(), "snapshot directory was written")
    components = summary["components"]
    for key in ("crm", "auth", "jobs"):
        check(components[key]["present"], f"snapshot contains the {key} database")
    check(
        components["crm"]["tables"] > 0,
        "the CRM component has tables",
        str(components["crm"]["tables"]),
    )


def restore_and_verify(snapshot: Path, restored: Path) -> None:
    result = install_backup.restore_install(snapshot, restored)
    check(result["restored"], "restore reported success")

    for key, filename in (
        ("crm", "crm.sqlite3"),
        ("auth", "auth.sqlite3"),
        ("jobs", "jobs.sqlite3"),
    ):
        path = restored / filename
        check(path.is_file(), f"restored {key} database file exists")
        connection = sqlite3.connect(path)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            connection.close()
        check(integrity == "ok", f"{key} passes PRAGMA integrity_check", str(integrity))

    connection = sqlite3.connect(restored / "crm.sqlite3")
    try:
        count = connection.execute(
            "SELECT COUNT(*) FROM companies WHERE name = ?", (COMPANY_NAME,)
        ).fetchone()[0]
    finally:
        connection.close()
    check(count == 1, "the seeded company survived the restore", str(count))

    connection = sqlite3.connect(restored / "auth.sqlite3")
    try:
        users = connection.execute(
            "SELECT COUNT(*) FROM users WHERE email = ?", (ADMIN_EMAIL,)
        ).fetchone()[0]
    finally:
        connection.close()
    check(users == 1, "the seeded account survived the restore", str(users))

    queue = JobStore(str(restored / "jobs.sqlite3"))
    try:
        stats = queue.queue_stats()
    finally:
        queue.close()
    check(stats["queued"] == 1, "the seeded queued job survived the restore", str(stats))


def boot_against(restored: Path) -> None:
    """Start the real app on the restored files and read data back over HTTP."""
    settings = Settings(
        database_path=str(restored / "crm.sqlite3"),
        auth_database_path=str(restored / "auth.sqlite3"),
        jobs_database_path=str(restored / "jobs.sqlite3"),
        # The restored auth database already holds the drill account, so no
        # bootstrap password is supplied: signing in proves the restored file
        # is the one being used, not a freshly created empty database.
    )
    client = TestClient(create_app(settings))

    health = client.get("/api/health")
    check(health.status_code == 200, "app boots against the restored databases")

    login = client.post(
        "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    check(
        login.status_code == 200,
        "the account from the restored auth database can sign in",
        login.text,
    )
    headers = {"Authorization": f"Bearer {login.json()['token']}"}

    companies = client.get("/api/companies", headers=headers)
    check(companies.status_code == 200, "companies endpoint answers", companies.text)
    names = [row["name"] for row in companies.json()]
    check(COMPANY_NAME in names, "restored company is served by the API", str(names))

    readiness = client.get("/api/admin/readiness", headers=headers)
    check(readiness.status_code == 200, "restored install reports ready", readiness.text)
    queue = readiness.json()["checks"]["job_queue"]
    check(queue["queued"] == 1, "the restored queue is reported by readiness", str(queue))


def fail_closed_checks(snapshot: Path, restored: Path, directory: Path) -> None:
    try:
        install_backup.restore_install(snapshot, restored)
    except ValidationError as exc:
        check("refusing to overwrite" in str(exc), "restore refuses an existing target")
    else:
        raise DrillError("restore overwrote an existing destination")

    try:
        install_backup.restore_install(
            directory / "absent", destination=directory / "out"
        )
    except NotFoundError:
        check(True, "restore fails closed on a missing snapshot")
    else:
        raise DrillError("restore accepted a missing snapshot")

    # A snapshot with no auth database would restore into an install nobody can
    # sign in to; that must be refused rather than half-restored.
    partial = directory / "partial-snapshot"
    partial.mkdir()
    (partial / "crm.sqlite3").write_bytes((snapshot / "crm.sqlite3").read_bytes())
    (partial / install_backup.MANIFEST_NAME).write_text(
        '{"version": 1, "components": {"crm": {"filename": "crm.sqlite3", "present": true}}}',
        encoding="utf-8",
    )
    try:
        install_backup.restore_install(partial, directory / "partial-restore")
    except ValidationError as exc:
        check("incomplete" in str(exc), "an incomplete snapshot is refused", str(exc))
    else:
        raise DrillError("restore accepted a snapshot with no auth database")

    try:
        install_backup.backup_install({"crm": snapshot / "crm.sqlite3"}, directory / "crm-only")
    except ValidationError as exc:
        check("missing or empty" in str(exc), "backup refuses to omit identities", str(exc))
    else:
        raise DrillError("backup produced a snapshot with no auth database")


def main() -> int:
    print("backup/restore drill")
    with tempfile.TemporaryDirectory(prefix="media-house-drill-") as temporary:
        directory = Path(temporary)
        snapshot = directory / "snapshot"
        restored = directory / "restored"

        sources = build_source_install(directory)
        take_snapshot(sources, snapshot)
        restore_and_verify(snapshot, restored)
        boot_against(restored)
        fail_closed_checks(snapshot, restored, directory)
    print("ALL DRILL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DrillError as exc:
        print(f"DRILL FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
