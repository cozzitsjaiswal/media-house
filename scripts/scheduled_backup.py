#!/usr/bin/env python3
"""Take a timestamped install snapshot and prune old ones.

Run by ``deploy/systemd/media-house-backup.service`` (scheduled by
``media-house-backup.timer``), but usable by hand:

    .venv/bin/python scripts/scheduled_backup.py
    .venv/bin/python scripts/scheduled_backup.py --dry-run

It reads the same ``Settings`` the API uses, so the snapshot lands in the
``backups_dir`` that ``GET /api/admin/readiness`` already inspects, and the
retention window is derived from ``backup_max_age_hours`` (the age at which
readiness calls a snapshot stale): a snapshot is kept for twice that long, and
the newest three are always kept regardless of age, so a long outage between
runs cannot prune the only restorable copy.

``backup_install`` refuses to overwrite an existing destination, so every run
gets its own UTC timestamp directory.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_house.install_backup import MANIFEST_NAME, backup_install  # noqa: E402
from media_house_api.config import load_settings  # noqa: E402

MINIMUM_KEPT = 3


def _snapshot_names(backups_dir: Path) -> list[str]:
    """Names of restorable snapshots (a directory holding a manifest), newest first."""
    found = [
        (entry.stat().st_mtime, entry.name)
        for entry in backups_dir.iterdir()
        if entry.is_dir() and (entry / MANIFEST_NAME).is_file()
    ]
    return [name for _, name in sorted(found, reverse=True)]


def prune(backups_dir: Path, keep_seconds: float) -> list[str]:
    """Delete snapshots older than ``keep_seconds``, always keeping the newest few."""
    now = time.time()
    removed: list[str] = []
    for name in _snapshot_names(backups_dir)[MINIMUM_KEPT:]:
        snapshot = backups_dir / name
        if now - snapshot.stat().st_mtime <= keep_seconds:
            continue
        shutil.rmtree(snapshot)
        removed.append(name)
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be written and pruned without writing anything",
    )
    args = parser.parse_args(argv)

    settings = load_settings()
    backups_dir = Path(settings.backups_dir).expanduser()
    # Twice the staleness window, so one missed run is not a data-loss event.
    keep_seconds = settings.backup_max_age_hours * 3600 * 2
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = backups_dir / stamp
    if destination.exists():  # two runs inside the same second
        destination = backups_dir / f"{stamp}-{os.getpid()}"

    sources = {
        "crm": settings.database_path,
        "auth": settings.auth_database_path,
        "jobs": settings.jobs_database_path,
    }
    summary: dict[str, object] = {
        "backups_dir": str(backups_dir),
        "snapshot": destination.name,
        "keep_seconds": keep_seconds,
        "sources": sources,
    }
    if args.dry_run:
        summary["dry_run"] = True
        print(json.dumps(summary, indent=2))
        return 0

    backup_install(sources, destination)
    summary["pruned"] = prune(backups_dir, keep_seconds)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
