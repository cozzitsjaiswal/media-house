#!/usr/bin/env python3
"""Backup/restore drill: snapshot a store, restore it, verify it, boot the API.

The check an operator would run before a pilot, automated so CI runs it on every
push. Nothing outside a temporary directory is touched.

Steps:
  1. Build a source store and write known rows through the public store API.
  2. Take a snapshot and confirm the table list.
  3. Restore into a NEW file, run ``PRAGMA integrity_check`` and prove the
     seeded rows came back.
  4. Boot the real app (``create_app``) against the restored file, sign in as
     the bootstrap administrator and read the seeded company back over HTTP, so
     the data is proven usable rather than merely present.
  5. Prove the failure modes: an existing destination is refused and a missing
     snapshot fails closed.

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

from media_house.errors import NotFoundError, ValidationError
from media_house.store import MediaHouseStore
from media_house_api.config import Settings
from media_house_api.main import create_app

ADMIN_EMAIL = "admin@local"
ADMIN_PASSWORD = "drill-admin-pass-1"
COMPANY_NAME = "DrillCo"


class DrillError(Exception):
    """A drill check failed."""


def check(condition: bool, label: str, detail: str = "") -> None:
    if not condition:
        raise DrillError(f"{label}{f': {detail}' if detail else ''}")
    print(f"  ok  {label}")


def take_snapshot(source: Path, snapshot: Path) -> None:
    with MediaHouseStore(source) as store:
        store.create_company(
            name=COMPANY_NAME, region="Maharashtra", industry="industrial-services"
        )
        summary = store.backup(snapshot)
    check(snapshot.is_file(), "snapshot file was written")
    check("companies" in summary["tables"], "snapshot contains the companies table")


def restore_and_verify(snapshot: Path, restored: Path) -> None:
    # ``restore`` repoints whichever store it is called on, so use a scratch
    # store: the drill has no reason to reopen the source database.
    with MediaHouseStore(":memory:") as scratch:
        result = scratch.restore(snapshot, destination=restored)
    check(result["restored"], "restore reported success")
    check(restored.is_file(), "restored database file exists")

    connection = sqlite3.connect(restored)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        check(integrity == "ok", "PRAGMA integrity_check returned ok", str(integrity))
        count = connection.execute(
            "SELECT COUNT(*) FROM companies WHERE name = ?", (COMPANY_NAME,)
        ).fetchone()[0]
        check(count == 1, "the seeded company survived the restore", str(count))
    finally:
        connection.close()


def boot_against(restored: Path) -> None:
    """Start the real app on the restored file and read data back over HTTP."""
    settings = Settings(
        database_path=str(restored),
        auth_database_path=str(restored.parent / "drill-auth.sqlite3"),
        # Otherwise the job queue defaults to a path under the working
        # directory and the drill would write into the checkout.
        jobs_database_path=str(restored.parent / "drill-jobs.sqlite3"),
        admin_password=ADMIN_PASSWORD,
    )
    client = TestClient(create_app(settings))

    health = client.get("/api/health")
    check(health.status_code == 200, "app boots against the restored database")

    login = client.post(
        "/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
    )
    check(login.status_code == 200, "bootstrap administrator can sign in", login.text)
    headers = {"Authorization": f"Bearer {login.json()['token']}"}

    companies = client.get("/api/companies", headers=headers)
    check(companies.status_code == 200, "companies endpoint answers", companies.text)
    names = [row["name"] for row in companies.json()]
    check(COMPANY_NAME in names, "restored company is served by the API", str(names))


def fail_closed_checks(snapshot: Path, restored: Path, directory: Path) -> None:
    with MediaHouseStore(":memory:") as scratch:
        try:
            scratch.restore(snapshot, destination=restored)
        except ValidationError as exc:
            check("refusing to overwrite" in str(exc), "restore refuses an existing target")
        else:
            raise DrillError("restore overwrote an existing destination")

        try:
            scratch.restore(
                directory / "absent.sqlite3", destination=directory / "out.sqlite3"
            )
        except NotFoundError:
            check(True, "restore fails closed on a missing snapshot")
        else:
            raise DrillError("restore accepted a missing snapshot")


def main() -> int:
    print("backup/restore drill")
    with tempfile.TemporaryDirectory(prefix="media-house-drill-") as temporary:
        directory = Path(temporary)
        snapshot = directory / "snapshot.sqlite3"
        restored = directory / "restored.sqlite3"

        take_snapshot(directory / "source.sqlite3", snapshot)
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
