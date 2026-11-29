"""Unit tests for the durable login throttle.

A fake clock is injected so lockout expiry and the sliding window are tested
deterministically instead of by sleeping, and every test uses a real SQLite file
so restart persistence and cross-worker sharing are exercised too.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_house_api.throttle import (  # noqa: E402
    EMAIL_LOCKOUT_SECONDS,
    EMAIL_MAX_FAILURES,
    EMAIL_MAX_FAILURES_PER_SOURCE,
    EMAIL_WINDOW_SECONDS,
    IP_LOCKOUT_SECONDS,
    IP_MAX_FAILURES,
    PENDING_TTL_SECONDS,
    LoginThrottle,
    build_email_throttle,
    build_ip_throttle,
)


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def wait_for(throttle: LoginThrottle, key: str) -> int:
    """Ask how long a key must wait, without leaving an attempt reserved."""
    wait = throttle.reserve(key)
    if wait == 0:
        throttle.release(key)
    return wait


class LoginThrottleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = str(Path(self.tmp.name) / "auth.sqlite3")
        self.clock = FakeClock()
        self.throttle = self._open()

    def _open(self, **overrides) -> LoginThrottle:
        values = {
            "scope": "test",
            "max_failures": 3,
            "window_seconds": 100,
            "lockout_seconds": 50,
            "clock": self.clock,
        }
        values.update(overrides)
        throttle = LoginThrottle(self.database, **values)
        self.addCleanup(throttle.close)
        return throttle

    def _email(self) -> LoginThrottle:
        throttle = build_email_throttle(self.database, clock=self.clock)
        self.addCleanup(throttle.close)
        return throttle

    def test_threshold_reached_locks_the_key(self):
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 50)
        self.assertEqual(wait_for(self.throttle, "k"), 50)

    def test_lockout_expires_and_clears_the_counter(self):
        for _ in range(3):
            self.throttle.record_failure("k")
        self.clock.advance(49)
        self.assertEqual(wait_for(self.throttle, "k"), 1)
        self.clock.advance(1)
        self.assertEqual(wait_for(self.throttle, "k"), 0)
        # The lockout also cleared the failures: one more miss does not relock.
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(wait_for(self.throttle, "k"), 0)

    def test_old_failures_leave_the_window(self):
        for _ in range(2):
            self.throttle.record_failure("k")
        self.clock.advance(101)
        # The two stale failures no longer count toward the threshold.
        self.assertEqual(wait_for(self.throttle, "k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 50)

    def test_keys_are_independent_and_clear_resets_one(self):
        for _ in range(3):
            self.throttle.record_failure("a")
        self.assertEqual(wait_for(self.throttle, "a"), 50)
        self.assertEqual(wait_for(self.throttle, "b"), 0)
        self.throttle.clear("a")
        self.assertEqual(wait_for(self.throttle, "a"), 0)

    def test_one_source_cannot_lock_the_account(self):
        throttle = self._email()
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            self.assertEqual(
                throttle.record_failure("someone@local", source="198.51.100.1"), 0
            )
        # The attacking source has spent its quota for this account...
        self.assertGreaterEqual(
            throttle.reserve("someone@local", source="198.51.100.1"), 1
        )
        # ...but a different source is still allowed: the account is not locked.
        self.assertEqual(
            throttle.reserve("someone@local", source="198.51.100.2"), 0
        )
        throttle.release("someone@local", source="198.51.100.2")

    def test_account_locks_only_across_distinct_sources(self):
        throttle = self._email()
        for source in ("198.51.100.1", "198.51.100.2"):
            for _ in range(2):
                self.assertEqual(
                    throttle.record_failure("someone@local", source=source), 0
                )
        # The fifth failure arrives from a third source and locks the account.
        self.assertEqual(
            throttle.record_failure("someone@local", source="198.51.100.3"),
            EMAIL_LOCKOUT_SECONDS,
        )
        self.assertEqual(
            throttle.reserve("someone@local", source="198.51.100.4"),
            EMAIL_LOCKOUT_SECONDS,
        )
        self.assertTrue(throttle.clear("someone@local"))
        self.assertEqual(
            throttle.reserve("someone@local", source="198.51.100.4"), 0
        )
        throttle.release("someone@local", source="198.51.100.4")

    def test_a_refused_source_recovers_as_the_window_moves(self):
        throttle = self._email()
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            throttle.record_failure("someone@local", source="198.51.100.1")
        self.assertGreaterEqual(
            throttle.reserve("someone@local", source="198.51.100.1"), 1
        )
        self.clock.advance(EMAIL_WINDOW_SECONDS)
        self.assertEqual(
            throttle.reserve("someone@local", source="198.51.100.1"), 0
        )
        throttle.release("someone@local", source="198.51.100.1")

    def test_clear_reports_whether_attempts_were_refused(self):
        throttle = self._email()
        # A few failures still allow attempts, so nothing was throttled.
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE - 1):
            throttle.record_failure("someone@local", source="198.51.100.1")
        self.assertFalse(throttle.clear("someone@local"))
        # A source that spent its quota is actually refused.
        for _ in range(EMAIL_MAX_FAILURES_PER_SOURCE):
            throttle.record_failure("someone@local", source="198.51.100.1")
        self.assertTrue(throttle.clear("someone@local"))
        self.assertFalse(throttle.clear("someone@local"))

    def test_clear_forgets_distributed_failures(self):
        throttle = self._email()
        for index in range(EMAIL_MAX_FAILURES - 1):
            self.assertEqual(
                throttle.record_failure(
                    "someone@local", source=f"198.51.100.{index}"
                ),
                0,
            )
        self.assertEqual(
            throttle.record_failure("someone@local", source="198.51.100.9"),
            EMAIL_LOCKOUT_SECONDS,
        )
        self.assertTrue(throttle.clear("someone@local"))
        self.assertEqual(throttle.reserve("someone@local", source="198.51.100.9"), 0)
        throttle.release("someone@local", source="198.51.100.9")

    def test_concurrent_failures_never_exceed_the_threshold(self):
        throttle = self._open(max_failures=5, lockout_seconds=50)
        barrier = threading.Barrier(40)
        results: list[int] = []
        results_lock = threading.Lock()

        def attempt() -> None:
            barrier.wait()
            outcome = throttle.record_failure("burst")
            with results_lock:
                results.append(outcome)

        threads = [threading.Thread(target=attempt) for _ in range(40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # Exactly four misses were counted; every other thread saw the lockout
        # instead of appending to a bucket that was already full.
        self.assertEqual(results.count(0), 4)
        self.assertEqual(results.count(50), 36)
        self.assertEqual(wait_for(throttle, "burst"), 50)

    def test_concurrent_reservations_are_capped(self):
        throttle = self._open(max_failures=3, lockout_seconds=50)
        barrier = threading.Barrier(20)
        granted: list[int] = []
        granted_lock = threading.Lock()

        def attempt() -> None:
            barrier.wait()
            wait = throttle.reserve("burst")
            if wait == 0:
                with granted_lock:
                    granted.append(wait)

        threads = [threading.Thread(target=attempt) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # The check and the reservation share one transaction, so a burst
        # cannot squeeze more than the threshold past the check.
        self.assertEqual(len(granted), 3)

    def test_reservations_count_toward_the_threshold(self):
        for _ in range(3):
            self.assertEqual(self.throttle.reserve("k"), 0)
        # Three attempts are in flight, so a fourth concurrent guess is asked
        # to retry instead of joining the burst.
        self.assertEqual(self.throttle.reserve("k"), 1)
        self.throttle.release("k")
        self.assertEqual(self.throttle.reserve("k"), 0)
        # Recording failures resolves the reservations and reaches the limit.
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 50)
        self.assertEqual(wait_for(self.throttle, "k"), 50)

    def test_clear_forgets_in_flight_reservations(self):
        for _ in range(3):
            self.assertEqual(self.throttle.reserve("k"), 0)
        self.assertEqual(self.throttle.reserve("k"), 1)
        # A successful attempt drops the key, so the reservations cannot
        # linger and hold it at its limit.
        self.throttle.clear("k")
        for _ in range(3):
            self.assertEqual(self.throttle.reserve("k"), 0)

    def test_counters_survive_a_restart(self):
        # Two failures, then a fresh instance on the same file counts the third
        # as the one that crosses the threshold.
        self.assertEqual(self.throttle.record_failure("k"), 0)
        self.assertEqual(self.throttle.record_failure("k"), 0)
        restarted = self._open()
        self.assertEqual(restarted.record_failure("k"), 50)
        self.assertEqual(restarted.reserve("k"), 50)

    def test_workers_share_reservations(self):
        worker = self._open()
        for _ in range(3):
            self.assertEqual(self.throttle.reserve("k"), 0)
        # The fourth in-flight attempt is refused, whichever worker asks.
        self.assertEqual(worker.reserve("k"), 1)
        self.throttle.release("k")
        self.assertEqual(worker.reserve("k"), 0)
        worker.release("k")

    def test_workers_share_clears(self):
        for _ in range(3):
            self.throttle.record_failure("k")
        worker = self._open()
        self.assertTrue(worker.clear("k"))
        self.assertEqual(self.throttle.reserve("k"), 0)
        self.throttle.release("k")

    def test_expired_state_is_deleted_not_just_ignored(self):
        for _ in range(3):
            self.throttle.record_failure("old")
        self.assertEqual(self.throttle.reserve("stale"), 0)
        # setUp uses a 100-second window; the pending TTL is the longer bound.
        self.clock.advance(max(100, PENDING_TTL_SECONDS) + 1)
        # Any operation prunes the whole scope, not only the key it touches.
        self.assertEqual(self.throttle.reserve("trigger"), 0)
        connection = sqlite3.connect(self.database)
        try:
            counts = {
                table: connection.execute(
                    f"SELECT COUNT(*) FROM {table}"  # noqa: S608 - fixed names
                ).fetchone()[0]
                for table in (
                    "login_throttle_failures",
                    "login_throttle_locks",
                    "login_throttle_pending",
                )
            }
        finally:
            connection.close()
        # Only the reservation this call made is left.
        self.assertEqual(
            counts,
            {
                "login_throttle_failures": 0,
                "login_throttle_locks": 0,
                "login_throttle_pending": 1,
            },
        )

    def test_abandoned_reservations_expire(self):
        for _ in range(3):
            self.assertEqual(self.throttle.reserve("k"), 0)
        worker = self._open()
        self.assertEqual(worker.reserve("k"), 1)
        # A worker that died mid-request must not hold the key forever.
        self.clock.advance(PENDING_TTL_SECONDS + 1)
        self.assertEqual(worker.reserve("k"), 0)
        worker.release("k")

    def test_ip_policy_threshold_is_twenty(self):
        throttle = build_ip_throttle(self.database, clock=self.clock)
        self.addCleanup(throttle.close)
        for _ in range(IP_MAX_FAILURES - 1):
            self.assertEqual(throttle.record_failure("203.0.113.7"), 0)
        self.assertEqual(throttle.record_failure("203.0.113.7"), IP_LOCKOUT_SECONDS)
        self.assertEqual(wait_for(throttle, "203.0.113.7"), IP_LOCKOUT_SECONDS)
        # Another address is still allowed.
        self.assertEqual(wait_for(throttle, "203.0.113.8"), 0)
        # And the lockout expires for the blocked address.
        self.clock.advance(IP_LOCKOUT_SECONDS)
        self.assertEqual(wait_for(throttle, "203.0.113.7"), 0)


_REPO_ROOT = Path(__file__).resolve().parents[1]

_CHILD = """
import sys
sys.path.insert(0, sys.argv[1])
from media_house_api.throttle import LoginThrottle

throttle = LoginThrottle(
    sys.argv[2], scope="test", max_failures=3, window_seconds=100, lockout_seconds=50
)
mode = sys.argv[3]
if mode == "lock":
    for _ in range(3):
        throttle.record_failure("k")
elif mode == "reserve":
    for _ in range(3):
        assert throttle.reserve("k") == 0
throttle.close()
print("done")
"""


class CrossProcessTest(unittest.TestCase):
    """State written by one OS process must be enforced by another."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.database = str(Path(self.tmp.name) / "auth.sqlite3")

    def _child(self, mode: str) -> None:
        completed = subprocess.run(
            [sys.executable, "-c", _CHILD, str(_REPO_ROOT), self.database, mode],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("done", completed.stdout)

    def _parent(self) -> LoginThrottle:
        throttle = LoginThrottle(
            self.database,
            scope="test",
            max_failures=3,
            window_seconds=100,
            lockout_seconds=50,
        )
        self.addCleanup(throttle.close)
        return throttle

    def test_a_lock_written_by_another_process_is_enforced(self):
        self._child("lock")
        wait = self._parent().reserve("k")
        self.assertGreater(wait, 0)
        self.assertLessEqual(wait, 50)

    def test_reservations_from_another_process_still_count(self):
        self._child("reserve")
        # The child exited without releasing its three reservations, so they
        # still hold the key until the TTL expires.
        self.assertEqual(self._parent().reserve("k"), 1)


if __name__ == "__main__":
    unittest.main()
