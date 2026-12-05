"""Owner-only filesystem permissions for the databases an install keeps.

The CRM store, the identity store and the job queue each own a SQLite file. The
identity store holds password hashes and live session rows, so a database file
readable by another account is as bad as a readable snapshot of it. SQLite
creates a file with the process umask (0644 on a typical install), so each store
restricts its own file before opening it.
"""

from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path

DATABASE_FILE_MODE = 0o600

# SQLite creates these beside the database: the rollback journal, and the
# write-ahead log plus its shared-memory index.
_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")


def ensure_owner_only(path: str | os.PathLike[str]) -> None:
    """Create ``path`` owner-only, or tighten an existing database file.

    Called before the database is opened, so the file is never briefly readable
    by another account between creation and a later ``chmod``. An existing file
    is tightened too, which fixes an install created under a permissive umask.

    SQLite creates a *new* sidecar with the mode of the database file, so once
    the database is owner-only the sidecars it creates are too. A sidecar left
    behind by a crash keeps whatever mode it had, and reopening the database
    does not tighten it, so existing sidecars are restricted here as well.

    In-memory and empty paths are left alone: they have no file to restrict.
    """
    if not path or os.fspath(path) == ":memory:":
        return
    target = Path(os.fspath(path)).expanduser()
    if not target.exists():
        # O_CREAT with an explicit mode ignores the umask for this one file,
        # unlike setting the process umask, which is global and thread-unsafe.
        os.close(os.open(target, os.O_CREAT | os.O_WRONLY, DATABASE_FILE_MODE))
    os.chmod(target, DATABASE_FILE_MODE)
    for suffix in _SIDECAR_SUFFIXES:
        # Absent in the normal case, and a sidecar can vanish between the check
        # and the chmod if SQLite closes it, so a miss is not an error.
        with suppress(FileNotFoundError):
            os.chmod(f"{target}{suffix}", DATABASE_FILE_MODE)
