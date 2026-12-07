"""Install-wide snapshots covering every SQLite database an install needs.

One Media House install keeps three separate SQLite files: the CRM store, the
identity store (users and sessions) and the durable job queue. Backing up only
the CRM file produces a snapshot that restores into an install nobody can sign
in to and whose queued work has vanished, so a snapshot is a *set*:

    <snapshot>/crm.sqlite3
    <snapshot>/auth.sqlite3
    <snapshot>/jobs.sqlite3
    <snapshot>/manifest.json

Each file is copied with the SQLite online backup API, so a component is a
consistent point-in-time copy even while its database is being written. The
copies are not one atomic instant across all three files: a job that commits
between the CRM and queue copies can appear in one and not the other. The
manifest records what was captured so a restore can be checked, and the drill
reports the window rather than implying cross-file atomicity.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .errors import NotFoundError, ValidationError
from .permissions import DATABASE_FILE_MODE
from .sqlite_tuning import make_self_contained

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1


@dataclass(frozen=True)
class Component:
    """One SQLite file that makes up an install."""

    key: str
    filename: str
    required: bool


COMPONENTS: tuple[Component, ...] = (
    Component("crm", "crm.sqlite3", True),
    Component("auth", "auth.sqlite3", True),
    Component("jobs", "jobs.sqlite3", False),
)

_BY_KEY = {component.key: component for component in COMPONENTS}


def _resolved(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(path))


def _copy_database(source: str, destination: str) -> int:
    """Copy one database with the online backup API; return its table count.

    Everything but the file size is judged from the copy: a missing file, a
    zero-byte file and a file that is not SQLite each yield no usable tables,
    so the source never has to be opened a second time to answer the same
    question.  A file that is not a database at all raises ``sqlite3.Error``
    rather than looking empty.
    """
    source_connection = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    target_connection = sqlite3.connect(destination)
    try:
        source_connection.backup(target_connection)
        tables = target_connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
        ).fetchone()[0]
        # The copy inherits the live database's WAL mode. Leaving it in WAL
        # writes the snapshot as a file plus a -wal holding recent frames, and
        # a restore that copies only the .sqlite3 file would silently lose
        # them. One self-contained file per component is the whole contract.
        make_self_contained(target_connection)
        return tables
    finally:
        target_connection.close()
        source_connection.close()


def backup_install(
    sources: Mapping[str, str | os.PathLike[str]],
    destination: str | os.PathLike[str],
) -> dict[str, Any]:
    """Write a snapshot of every install database into ``destination``.

    ``sources`` maps a component key (``crm``, ``auth``, ``jobs``) to its live
    path. A required component that is missing or empty fails closed: a
    snapshot that silently omits identities is worse than no snapshot, because
    it looks restorable. The jobs queue is optional, so a fresh install with no
    queue file still backs up.

    A failure part-way leaves no half-written snapshot behind: the files are
    written into a temporary directory and moved into place only once every
    component has been copied.
    """
    unknown = set(sources) - set(_BY_KEY)
    if unknown:
        raise ValidationError(
            "unknown backup component(s): " + ", ".join(sorted(unknown))
        )
    destination_path = Path(os.fspath(destination)).expanduser()
    if destination_path.exists():
        raise ValidationError(
            f"backup destination already exists; refusing to overwrite: {destination_path}"
        )
    destination_path.parent.mkdir(parents=True, exist_ok=True)

    live = {key: _resolved(path) for key, path in sources.items()}
    # Copying a database onto itself truncates it, so refuse before writing.
    for key, path in live.items():
        if _resolved(destination_path) == path:
            raise ValidationError(
                f"refusing to back up {key} onto itself: source and destination "
                "resolve to the same file"
            )

    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "components": {},
    }
    staging = Path(tempfile.mkdtemp(prefix=".backup-", dir=str(destination_path.parent)))
    try:
        for component in COMPONENTS:
            source = live.get(component.key)
            target = staging / component.filename
            tables = 0
            if source is not None:
                try:
                    tables = _copy_database(source, str(target))
                except sqlite3.Error as exc:
                    raise ValidationError(
                        f"cannot back up the {component.key} database at {source}: {exc}"
                    ) from exc
                if tables:
                    os.chmod(target, DATABASE_FILE_MODE)
                else:
                    # Present but empty: a component that was never written to.
                    # Keep no unusable copy of it in the snapshot.
                    target.unlink()
            if not tables and component.required:
                raise ValidationError(
                    f"cannot back up: the {component.key} database is missing or "
                    f"empty ({source or 'no path configured'}). A snapshot without "
                    "it would not restore into a working install."
                )
            manifest["components"][component.key] = {
                "filename": component.filename,
                "present": bool(tables),
                "tables": tables,
            }

        manifest_path = staging / MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )
        os.chmod(manifest_path, DATABASE_FILE_MODE)
        os.replace(staging, destination_path)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return {
        "destination": str(destination_path),
        "components": {
            key: {
                "filename": entry["filename"],
                "present": entry["present"],
                "tables": entry["tables"],
            }
            for key, entry in manifest["components"].items()
        },
        "manifest": str(destination_path / MANIFEST_NAME),
    }


def read_manifest(snapshot: str | os.PathLike[str]) -> dict[str, Any]:
    """Load a snapshot's manifest, refusing a directory that is not a snapshot."""
    path = Path(os.fspath(snapshot)).expanduser()
    manifest_path = path / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ValidationError(
            f"not a Media House snapshot: {path} has no {MANIFEST_NAME}"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValidationError(f"snapshot manifest is unreadable: {exc}") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("components"), dict):
        raise ValidationError("snapshot manifest is malformed")
    return manifest


def restore_install(
    snapshot: str | os.PathLike[str],
    destination: str | os.PathLike[str],
) -> dict[str, Any]:
    """Restore a snapshot set into a NEW directory of database files.

    Never overwrites an existing database: if any restored file is already
    present, the whole restore fails closed, so a partial overwrite cannot mix
    new and old data. Each restored file gets an ``integrity_check`` and the
    snapshot's owner-only mode, since a restored identity store is as
    sensitive as the one it came from. A component the snapshot did not
    capture is simply absent from the result, and a missing required component
    is an error rather than a silent gap.
    """
    snapshot_path = Path(os.fspath(snapshot)).expanduser()
    destination_path = Path(os.fspath(destination)).expanduser()
    if not snapshot_path.is_dir():
        raise NotFoundError(f"backup not found: {snapshot_path}")

    manifest = read_manifest(snapshot_path)
    components = manifest["components"]

    missing = [
        component.key
        for component in COMPONENTS
        if component.required and not components.get(component.key, {}).get("present")
    ]
    if missing:
        raise ValidationError(
            "snapshot is incomplete; it has no " + ", ".join(missing) + " database"
        )

    to_restore = [
        component
        for component in COMPONENTS
        if components.get(component.key, {}).get("present")
    ]
    # Check every listed file before writing anything: a snapshot whose manifest
    # claims a database it does not contain is incomplete, and discovering that
    # halfway through would leave a partial restore behind.
    absent = [
        component.filename
        for component in to_restore
        if not (snapshot_path / component.filename).is_file()
    ]
    if absent:
        raise ValidationError(
            "snapshot is incomplete; the manifest lists "
            + ", ".join(absent)
            + " but the file is missing"
        )

    if destination_path.exists() and not destination_path.is_dir():
        raise ValidationError(
            "restore target already exists; refusing to overwrite: "
            f"{destination_path}"
        )
    for component in to_restore:
        candidate = destination_path / component.filename
        if candidate.exists():
            raise ValidationError(
                f"restore target already exists; refusing to overwrite: {candidate}"
            )
    destination_path.mkdir(parents=True, exist_ok=True)

    restored: dict[str, Any] = {}
    for component in to_restore:
        source_file = snapshot_path / component.filename
        target_file = destination_path / component.filename
        _copy_database(str(source_file), str(target_file))
        os.chmod(target_file, DATABASE_FILE_MODE)
        with sqlite3.connect(str(target_file)) as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise ValidationError(
                f"restored {component.key} database failed SQLite integrity "
                f"check: {integrity}"
            )
        restored[component.key] = {
            "path": str(target_file),
            "tables": components[component.key].get("tables", 0),
            "integrity": integrity,
        }

    return {
        "source": str(snapshot_path),
        "destination": str(destination_path),
        "restored": True,
        "components": restored,
    }


def newest_snapshot(backups_dir: str | os.PathLike[str]) -> tuple[str, float] | None:
    """Return the newest snapshot name in ``backups_dir`` and its age.

    A snapshot is a directory holding a manifest, which is what makes it
    restorable: a partly written one is staged under a dot-prefixed name and
    only moved into place at the end, so a dot-prefixed directory is skipped.
    A CRM-only copy is a single file and is not a snapshot of the install, so it
    is not counted as one either.

    ``None`` means no usable snapshot exists, which is worth reporting as such
    rather than as an age of infinity. A missing or unreadable ``backups_dir``
    is that same answer: there is no directory, so there is no snapshot in it.
    """
    newest: tuple[str, float] | None = None
    now = time.time()
    try:
        with os.scandir(Path(os.fspath(backups_dir)).expanduser()) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir() or not (
                        Path(entry.path) / MANIFEST_NAME
                    ).is_file():
                        continue
                    # The directory's mtime is when it was moved into place, so
                    # it dates the snapshot even if a file inside is touched.
                    age = now - entry.stat().st_mtime
                except OSError:
                    # A snapshot removed mid-scan is not this check's problem.
                    continue
                if newest is None or age < newest[1]:
                    newest = (entry.name, age)
    except OSError:
        return None
    return newest
