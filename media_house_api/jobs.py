"""Durable SQLite job queue for autonomous Phase 2 workflows.

A job store owns its own SQLite file, so queueing is independent of CRM and
auth startup. All writes are serialized by a process lock and claim/update
statements compare the lock owner to prevent two workers from running one job.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from media_house.permissions import ensure_owner_only
from media_house.probe import WriteProbe, probe_write
from media_house.sqlite_tuning import configure_connection

from .security import now_iso

JOB_STATUSES = (
    "queued",
    "running",
    "succeeded",
    "failed",
    "dead_letter",
    "cancelled",
)
TERMINAL_JOB_STATUSES = ("succeeded", "dead_letter", "cancelled")
JOB_TYPES = (
    "discover_leads",
    "prepare_outreach_drafts",
    "prune_audit_logs",
    "send_approved_outreach",
)
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_STALE_SECONDS = 300

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    company_id INTEGER,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'dead_letter', 'cancelled')),
    payload_json TEXT NOT NULL,
    result_json TEXT,
    idempotency_key TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    run_after TEXT NOT NULL,
    locked_by TEXT,
    locked_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim
    ON jobs(status, run_after, id);
CREATE INDEX IF NOT EXISTS idx_jobs_queued_age
    ON jobs(created_at, id) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS idx_jobs_company
    ON jobs(company_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency
    ON jobs(company_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
"""

# SQLite treats NULLs as distinct, so the company-scoped index above cannot
# enforce install-wide keys. This partial index is created after legacy rows
# are deduplicated (see __init__).
_INSTALL_IDEMPOTENCY_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_install_idempotency
    ON jobs(idempotency_key)
    WHERE company_id IS NULL AND idempotency_key IS NOT NULL;
"""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class JobStore:
    """Own the jobs table with atomic claiming and bounded retry scheduling."""

    def __init__(
        self,
        database: str | Path,
        *,
        stale_seconds: int = DEFAULT_STALE_SECONDS,
    ) -> None:
        if stale_seconds <= 0:
            raise ValueError("stale_seconds must be positive")
        self.database = str(database)
        if self.database != ":memory:":
            Path(self.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            # Job payloads carry prospect and outreach detail, so the queue file
            # is owner-only like the two stores it works against.
            ensure_owner_only(self.database)
        self._stale_seconds = stale_seconds
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(self.database, check_same_thread=False, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        # The API enqueues and the worker claims from this file concurrently;
        # WAL plus a busy timeout lets them take turns instead of colliding.
        configure_connection(self.connection, database=self.database)
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(_SCHEMA)
        # SQLite treats NULLs as distinct, so older queues could hold duplicate
        # install-wide keys. Deduplicate before adding the enforcing index.
        legacy_keys = self.connection.execute(
            "SELECT id, idempotency_key FROM jobs WHERE company_id IS NULL AND idempotency_key IS NOT NULL ORDER BY id"
        ).fetchall()
        seen: set[str] = set()
        duplicates: list[int] = []
        for row in legacy_keys:
            if row["idempotency_key"] in seen:
                duplicates.append(row["id"])
            else:
                seen.add(row["idempotency_key"])
        if duplicates:
            with self._transaction() as connection:
                for row_id in duplicates:
                    connection.execute("DELETE FROM jobs WHERE id = ?", (row_id,))
        self.connection.executescript(_INSTALL_IDEMPOTENCY_INDEX)
        self.connection.commit()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
            except Exception:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()

    def write_probe(self) -> WriteProbe:
        """Report whether the queue database accepts writes right now.

        A queue that cannot be written to stops the background work even while
        every read still succeeds, so readiness covers it as well.
        """
        return probe_write(self.database, self.connection)

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        result["result"] = json.loads(result["result_json"]) if result["result_json"] is not None else None
        return result

    def create_job(
        self,
        *,
        company_id: int | None,
        job_type: str,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        run_after: str | None = None,
    ) -> dict[str, Any]:
        """Insert one queued job; a duplicate idempotency key returns the existing row."""
        if job_type not in JOB_TYPES:
            raise ValueError(f"unsupported job_type {job_type!r}")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if not isinstance(payload or {}, dict):
            raise ValueError("payload must be a JSON object")
        now = now_iso()
        stored_key = idempotency_key
        with self._transaction() as connection:
            try:
                cursor = connection.execute(
                    """INSERT INTO jobs
                       (company_id, job_type, status, payload_json, idempotency_key,
                        attempts, max_attempts, run_after, created_at, updated_at)
                       VALUES (?, ?, 'queued', ?, ?, 0, ?, ?, ?, ?)""",
                    (
                        company_id,
                        job_type,
                        _json(payload or {}),
                        stored_key,
                        max_attempts,
                        run_after or now,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                if idempotency_key is None:
                    raise
                existing = connection.execute(
                    "SELECT * FROM jobs WHERE company_id IS ? AND idempotency_key = ?",
                    (company_id, stored_key),
                ).fetchone()
                if existing is None:
                    raise
                return self._row(existing)  # type: ignore[return-value]
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return self._row(row)  # type: ignore[return-value]

    def get_job(self, job_id: int, *, company_id: int | None = None) -> dict[str, Any] | None:
        sql = "SELECT * FROM jobs WHERE id = ?"
        params: list[Any] = [job_id]
        if company_id is not None:
            sql += " AND company_id = ?"
            params.append(company_id)
        elif company_id is None:
            # An unscoped caller must only see install-wide jobs; tenant rows
            # stay invisible even when a caller guesses their id.
            sql += " AND company_id IS NULL"
        return self._row(self.connection.execute(sql, params).fetchone())

    def list_jobs(
        self,
        *,
        company_id: int | None = None,
        status: str | None = None,
        after: int | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if company_id is not None:
            clauses.append("company_id = ?")
            params.append(company_id)
        else:
            clauses.append("company_id IS NULL")
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if after is not None:
            clauses.append("id > ?")
            params.append(after)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.connection.execute(
            f"SELECT * FROM jobs{where} ORDER BY id LIMIT ?", (*params, limit)
        ).fetchall()
        return [self._row(row) for row in rows]  # type: ignore[misc]

    def queue_stats(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Report backlog size and how long the oldest queued job has waited.

        Backlog is every job still waiting to run: ``queued`` rows are eligible
        now, and a ``running`` row holds its slot until the worker finishes. The
        age is measured from when the job was first queued and is not clamped,
        so a clock skew shows up as a negative age rather than a healthy zero.
        """
        reference = now or datetime.now(timezone.utc)
        counts = {
            row["status"]: row["count"]
            for row in self.connection.execute(
                "SELECT status, COUNT(*) AS count FROM jobs GROUP BY status"
            ).fetchall()
        }
        oldest = self.connection.execute(
            "SELECT created_at FROM jobs WHERE status = 'queued' "
            "ORDER BY created_at, id LIMIT 1"
        ).fetchone()
        age_seconds: float | None = None
        if oldest is not None:
            age_seconds = round((reference - _dt(oldest["created_at"])).total_seconds(), 3)
        return {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "backlog": counts.get("queued", 0) + counts.get("running", 0),
            "oldest_queued_age_seconds": age_seconds,
            "dead_letter": counts.get("dead_letter", 0),
        }

    def recover_stale_locks(self) -> int:
        """Return running jobs whose worker vanished past the stale window."""
        cutoff = _iso(datetime.now(timezone.utc) - timedelta(seconds=self._stale_seconds))
        now = now_iso()
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE jobs SET status = 'queued', locked_by = NULL, locked_at = NULL,
                          last_error = ?, updated_at = ?
                   WHERE status = 'running' AND locked_at < ?""",
                ("stale lock recovered", now, cutoff),
            )
        return cursor.rowcount

    def claim_job(self, *, worker_id: str, job_types: tuple[str, ...] | None = None) -> dict[str, Any] | None:
        """Atomically claim the oldest runnable job for one worker."""
        if not worker_id:
            raise ValueError("worker_id is required")
        now = now_iso()
        types = job_types or JOB_TYPES
        placeholders = ", ".join("?" for _ in types)
        with self._transaction() as connection:
            # Requeue stale locks inside the same transaction as the claim so
            # a crashed worker cannot stall the queue between two operations.
            cutoff = _iso(datetime.now(timezone.utc) - timedelta(seconds=self._stale_seconds))
            connection.execute(
                """UPDATE jobs SET status = 'queued', locked_by = NULL,
                          locked_at = NULL, last_error = 'stale lock recovered',
                          updated_at = ?
                   WHERE status = 'running' AND locked_at < ?""",
                (now, cutoff),
            )
            row = connection.execute(
                f"""SELECT id FROM jobs
                    WHERE status = 'queued' AND run_after <= ?
                      AND job_type IN ({placeholders})
                    ORDER BY run_after, id LIMIT 1""",
                (now, *types),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """UPDATE jobs SET status = 'running', locked_by = ?, locked_at = ?,
                          attempts = attempts + 1, updated_at = ?
                   WHERE id = ? AND status = 'queued'""",
                (worker_id, now, now, row["id"]),
            )
            claimed = connection.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
        return self._row(claimed)

    def _finish(
        self,
        job_id: int,
        *,
        status: str,
        worker_id: str,
        result: Any = None,
        error: str | None = None,
        run_after: str | None = None,
    ) -> dict[str, Any] | None:
        now = now_iso()
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None or row["status"] != "running" or row["locked_by"] != worker_id:
                return None
            connection.execute(
                """UPDATE jobs SET status = ?, result_json = ?, last_error = ?,
                          run_after = ?, locked_by = NULL, locked_at = NULL,
                          updated_at = ?
                   WHERE id = ?""",
                (
                    status,
                    _json(result) if result is not None else None,
                    error,
                    run_after or row["run_after"],
                    now,
                    job_id,
                ),
            )
            updated = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row(updated)

    def succeed(self, job_id: int, *, worker_id: str, result: Any) -> dict[str, Any] | None:
        return self._finish(job_id, worker_id=worker_id, status="succeeded", result=result)

    def fail(self, job_id: int, *, worker_id: str, error: str) -> dict[str, Any] | None:
        """Return a queued job with exponential backoff, or dead-letter it."""
        now = datetime.now(timezone.utc)
        with self._lock:
            row = self.connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            if row["attempts"] >= row["max_attempts"]:
                return self._finish(
                    job_id, worker_id=worker_id, status="dead_letter", error=error
                )
            delay = min(3600, 2 ** max(0, row["attempts"] - 1))
            run_after = _iso(now + timedelta(seconds=delay))
        return self._finish(
            job_id, worker_id=worker_id, status="queued", error=error, run_after=run_after
        )

    def retry(self, job_id: int, *, company_id: int | None = None) -> dict[str, Any] | None:
        """Reset a failed or dead-lettered job for another attempt now."""
        now = now_iso()
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if (
                row is None
                or row["status"] not in ("failed", "dead_letter")
                or (company_id is not None and row["company_id"] != company_id)
                or (company_id is None and row["company_id"] is not None)
            ):
                return None
            connection.execute(
                """UPDATE jobs SET status = 'queued', run_after = ?, locked_by = NULL,
                          locked_at = NULL, last_error = NULL, attempts = 0,
                          result_json = NULL, updated_at = ?
                   WHERE id = ?""",
                (now, now, job_id),
            )
            updated = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row(updated)

    def cancel_pending_sends(
        self, *, draft_ids: tuple[int, ...] | list[int], company_id: int | None = None
    ) -> int:
        """Cancel queued/failed sends for these drafts and return how many stopped.

        Used when a prospect opts out: any send that has not started yet must
        never run. Running jobs are left to their worker, which re-checks
        permission immediately before sending.
        """
        wanted = {int(draft_id) for draft_id in draft_ids}
        if not wanted:
            return 0
        now = now_iso()
        cancelled = 0
        with self._transaction() as connection:
            rows = connection.execute(
                """SELECT id, company_id, payload_json FROM jobs
                   WHERE job_type = 'send_approved_outreach'
                     AND status IN ('queued', 'failed')"""
            ).fetchall()
            for row in rows:
                if company_id is not None and row["company_id"] != company_id:
                    continue
                try:
                    payload = json.loads(row["payload_json"])
                except ValueError:
                    continue
                try:
                    draft_id = int(payload.get("draft_id"))
                except (TypeError, ValueError):
                    continue
                if draft_id not in wanted:
                    continue
                connection.execute(
                    """UPDATE jobs SET status = 'cancelled', locked_by = NULL,
                              locked_at = NULL, last_error = 'recipient opted out',
                              updated_at = ? WHERE id = ?""",
                    (now, row["id"]),
                )
                cancelled += 1
        return cancelled

    def cancel(self, job_id: int, *, company_id: int | None = None) -> dict[str, Any] | None:
        """Cancel a queued or failed job; running work is left to its worker."""
        now = now_iso()
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if (
                row is None
                or row["status"] not in ("queued", "failed", "dead_letter")
                or (company_id is not None and row["company_id"] != company_id)
                or (company_id is None and row["company_id"] is not None)
            ):
                return None
            connection.execute(
                """UPDATE jobs SET status = 'cancelled', locked_by = NULL,
                          locked_at = NULL, updated_at = ? WHERE id = ?""",
                (now, job_id),
            )
            updated = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row(updated)
