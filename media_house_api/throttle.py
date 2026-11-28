"""In-process brute-force throttling for password sign-in.

The failure counters live in the API process, per application instance. That is
sufficient for the local-first, single-process deployment this project targets;
a multi-worker or multi-host deployment would need shared state (a database or
Redis backend) so guessing cannot be spread across workers.

Two policies are applied to every sign-in attempt: one keyed by the submitted
email address (targeted guessing against one account) and one keyed by the
client IP (guessing across many accounts). Only failures advance a counter, so
ordinary successful traffic is never throttled, and a successful sign-in clears
both buckets.

Unknown and known email addresses follow exactly the same path, so the throttle
does not become a new account-existence oracle.

The buckets are shared by every request thread in the process, so all state is
guarded by a lock. ``reserve()`` checks the lockout and notes an in-flight
attempt in one critical section: without that, a burst of concurrent guesses
could all pass the check before any of them recorded a failure.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class _Bucket:
    failures: list[float] = field(default_factory=list)
    # Attempts reserved by a caller that has not yet reported success/failure.
    pending: int = 0
    locked_until: float = 0.0


class LoginThrottle:
    """Sliding-window failure counter with a lockout period per key."""

    def __init__(
        self,
        *,
        max_failures: int,
        window_seconds: float,
        lockout_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        if max_failures < 1 or window_seconds <= 0 or lockout_seconds <= 0:
            raise ValueError("throttle limits must be positive")
        self._max_failures = max_failures
        self._window = float(window_seconds)
        self._lockout = float(lockout_seconds)
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: dict[str, _Bucket] = {}
        self._mutex = threading.Lock()

    def retry_after(self, key: str) -> int:
        """Return seconds to wait before this key may try again (0 = allowed)."""
        with self._mutex:
            return self._retry_after(key)

    def reserve(self, key: str) -> int:
        """Check the limit and count one attempt in flight, atomically.

        The reservation counts toward the threshold until ``record_failure()``
        or ``release()`` resolves it, so concurrent callers cannot all pass the
        check before any failure is recorded. A refusal caused only by other
        in-flight attempts asks the caller to retry shortly rather than
        imposing a lockout on traffic that may still succeed.
        """
        with self._mutex:
            now = self._clock()
            if key not in self._buckets:
                self._make_room()
            bucket = self._buckets.setdefault(key, _Bucket())
            remaining = self._lockout_remaining(bucket, now)
            if remaining:
                self._drop_if_empty(key, bucket)
                return remaining
            self._expire_lock(bucket)
            self._prune(bucket, now)
            if len(bucket.failures) + bucket.pending >= self._max_failures:
                self._drop_if_empty(key, bucket)
                return 1
            bucket.pending += 1
            return 0

    def release(self, key: str) -> None:
        """Give back a reservation for an attempt that produced no outcome."""
        with self._mutex:
            bucket = self._buckets.get(key)
            if bucket is None:
                return
            if bucket.pending > 0:
                bucket.pending -= 1
            self._drop_if_empty(key, bucket)

    def record_failure(self, key: str) -> int:
        """Count one failure; return a lockout duration if the key is now locked."""
        with self._mutex:
            now = self._clock()
            if key not in self._buckets:
                self._make_room()
            bucket = self._buckets.setdefault(key, _Bucket())
            if bucket.pending > 0:
                bucket.pending -= 1
            remaining = self._lockout_remaining(bucket, now)
            if remaining:
                self._drop_if_empty(key, bucket)
                return remaining
            self._expire_lock(bucket)
            self._prune(bucket, now)
            bucket.failures.append(now)
            if len(bucket.failures) >= self._max_failures:
                bucket.locked_until = now + self._lockout
                bucket.failures.clear()
                bucket.pending = 0
                self._make_room()
                return int(math.ceil(self._lockout))
            self._drop_if_empty(key, bucket)
            return 0

    def clear(self, key: str) -> None:
        with self._mutex:
            self._buckets.pop(key, None)

    def _retry_after(self, key: str) -> int:
        bucket = self._buckets.get(key)
        if bucket is None:
            return 0
        now = self._clock()
        if self._lockout_remaining(bucket, now):
            return self._lockout_remaining(bucket, now)
        self._expire_lock(bucket)
        self._prune(bucket, now)
        # In-flight attempts count too, so a saturated key asks for a retry
        # instead of reporting that it is clear.
        saturated = len(bucket.failures) + bucket.pending >= self._max_failures
        self._drop_if_empty(key, bucket)
        return 1 if saturated else 0

    def _lockout_remaining(self, bucket: _Bucket, now: float) -> int:
        if bucket.locked_until <= now:
            return 0
        return max(1, int(math.ceil(bucket.locked_until - now)))

    def _expire_lock(self, bucket: _Bucket) -> None:
        if bucket.locked_until:
            bucket.locked_until = 0.0
            bucket.failures.clear()

    def _prune(self, bucket: _Bucket, now: float) -> None:
        cutoff = now - self._window
        bucket.failures = [stamp for stamp in bucket.failures if stamp > cutoff]

    def _drop_if_empty(self, key: str, bucket: _Bucket) -> None:
        """Forget a key that has no failures, no in-flight attempt and no lock."""
        if (
            not bucket.failures
            and not bucket.pending
            and bucket.locked_until <= self._clock()
        ):
            self._buckets.pop(key, None)

    def _make_room(self) -> None:
        """Bound memory: drop the oldest keys when the map grows too large."""
        while self._buckets and len(self._buckets) >= self._max_keys:
            self._buckets.pop(next(iter(self._buckets)), None)


# Policy: targeted guessing against one account vs. spraying from one address.
EMAIL_MAX_FAILURES = 5
EMAIL_WINDOW_SECONDS = 15 * 60
EMAIL_LOCKOUT_SECONDS = 15 * 60

IP_MAX_FAILURES = 20
IP_WINDOW_SECONDS = 15 * 60
IP_LOCKOUT_SECONDS = 15 * 60


def build_email_throttle(clock: Callable[[], float] = time.monotonic) -> LoginThrottle:
    return LoginThrottle(
        max_failures=EMAIL_MAX_FAILURES,
        window_seconds=EMAIL_WINDOW_SECONDS,
        lockout_seconds=EMAIL_LOCKOUT_SECONDS,
        clock=clock,
    )


def build_ip_throttle(clock: Callable[[], float] = time.monotonic) -> LoginThrottle:
    return LoginThrottle(
        max_failures=IP_MAX_FAILURES,
        window_seconds=IP_WINDOW_SECONDS,
        lockout_seconds=IP_LOCKOUT_SECONDS,
        clock=clock,
    )
