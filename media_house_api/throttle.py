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

The email bucket records which client address produced each failure. A single
source that reaches its own limit is refused for that account, but the account
itself is locked only once failures arrive from several distinct sources: a
handful of bad passwords from one connection must not let that connection deny
a known user access. An administrator can clear a locked account with
``clear()``.

Unknown and known email addresses follow exactly the same path, so the throttle
does not become a new account-existence oracle.

The buckets are shared by every request thread in the process, so all state is
guarded by a lock. Every attempt must be reserved first: ``reserve()`` checks
the lockout and notes the in-flight attempt in one critical section, and is then
resolved by ``record_failure()``, ``release()`` or ``clear()``. Without that, a
burst of concurrent guesses could all pass the check before any of them recorded
a failure.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class _Bucket:
    # (timestamp, source) pairs in the window, oldest first.
    failures: list[tuple[float, str]] = field(default_factory=list)
    # Attempts reserved by a caller that has not yet reported success/failure,
    # counted per source so one connection cannot outrun its own limit.
    pending: dict[str, int] = field(default_factory=dict)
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
        per_source_max_failures: int | None = None,
        lockout_min_sources: int = 1,
    ) -> None:
        if max_failures < 1 or window_seconds <= 0 or lockout_seconds <= 0:
            raise ValueError("throttle limits must be positive")
        if per_source_max_failures is not None and per_source_max_failures < 1:
            raise ValueError("per-source limit must be positive")
        if lockout_min_sources < 1:
            raise ValueError("at least one source is required for a lockout")
        self._max_failures = max_failures
        self._window = float(window_seconds)
        self._lockout = float(lockout_seconds)
        self._clock = clock
        self._max_keys = max_keys
        self._per_source = per_source_max_failures
        # A lockout needs failures from this many distinct sources.
        self._min_sources = lockout_min_sources
        self._buckets: dict[str, _Bucket] = {}
        self._mutex = threading.Lock()

    def reserve(self, key: str, source: str = "") -> int:
        """Check the limit and count one attempt in flight, atomically.

        Returns seconds to wait (0 = proceed). A refusal caused only by other
        in-flight attempts answers 1 rather than imposing a lockout on traffic
        that may still succeed. The reservation counts toward the limit until
        ``record_failure()``, ``release()`` or ``clear()`` resolves it.
        """
        with self._mutex:
            now = self._clock()
            if key not in self._buckets:
                self._make_room()
            bucket = self._buckets.setdefault(key, _Bucket())
            remaining = self._lockout_remaining(bucket, now)
            if remaining:
                return remaining
            bucket.locked_until = 0.0
            self._prune(bucket, now)
            source_wait = self._source_wait(bucket, source, now)
            if source_wait:
                return source_wait
            # Cap attempts in flight, not attempts already resolved: a source
            # that has used up its failures must not close the account to
            # everyone else.
            if sum(bucket.pending.values()) >= self._max_failures:
                return 1
            bucket.pending[source] = bucket.pending.get(source, 0) + 1
            return 0

    def release(self, key: str, source: str = "") -> None:
        """Give back a reservation for an attempt that produced no outcome."""
        with self._mutex:
            bucket = self._buckets.get(key)
            if bucket is None:
                return
            self._unreserve(bucket, source)
            if (
                not bucket.failures
                and not bucket.pending
                and bucket.locked_until <= self._clock()
            ):
                self._buckets.pop(key, None)

    def record_failure(self, key: str, source: str = "") -> int:
        """Count one failure; return a lockout duration if the key is now locked."""
        with self._mutex:
            now = self._clock()
            if key not in self._buckets:
                self._make_room()
            bucket = self._buckets.setdefault(key, _Bucket())
            self._unreserve(bucket, source)
            remaining = self._lockout_remaining(bucket, now)
            if remaining:
                return remaining
            bucket.locked_until = 0.0
            self._prune(bucket, now)
            bucket.failures.append((now, source))
            if (
                len(bucket.failures) >= self._max_failures
                and len({origin for _, origin in bucket.failures}) >= self._min_sources
            ):
                bucket.locked_until = now + self._lockout
                bucket.failures.clear()
                bucket.pending.clear()
                return int(math.ceil(self._lockout))
            return 0

    def clear(self, key: str) -> bool:
        """Forget a key and every source under it.

        Reports whether the throttle would have refused an attempt at that
        moment: an active account lockout or a source that spent its quota. A
        key that merely holds a few failures reports ``False``.
        """
        with self._mutex:
            bucket = self._buckets.pop(key, None)
            if bucket is None:
                return False
            return self._refusing(bucket, self._clock())

    def _lockout_remaining(self, bucket: _Bucket, now: float) -> int:
        if bucket.locked_until <= now:
            return 0
        return max(1, int(math.ceil(bucket.locked_until - now)))

    def _refusing(self, bucket: _Bucket, now: float) -> bool:
        """Whether any attempt against this bucket would be refused now."""
        if self._lockout_remaining(bucket, now):
            return True
        if self._per_source is None:
            return False
        cutoff = now - self._window
        counts = dict(bucket.pending)
        for stamp, origin in bucket.failures:
            if stamp > cutoff:
                counts[origin] = counts.get(origin, 0) + 1
        return any(count >= self._per_source for count in counts.values())

    def _source_wait(self, bucket: _Bucket, source: str, now: float) -> int:
        """Seconds this source must wait for the key, ignoring the lockout."""
        if self._per_source is None:
            return 0
        stamps = [stamp for stamp, origin in bucket.failures if origin == source]
        used = len(stamps) + bucket.pending.get(source, 0)
        if used < self._per_source:
            return 0
        if len(stamps) < self._per_source:
            # Only in-flight attempts fill the quota; they resolve shortly.
            return 1
        # A slot frees up when the oldest counted failure leaves the window.
        return max(1, int(math.ceil(stamps[-self._per_source] + self._window - now)))

    def _unreserve(self, bucket: _Bucket, source: str) -> None:
        count = bucket.pending.get(source, 0)
        if count > 1:
            bucket.pending[source] = count - 1
        else:
            bucket.pending.pop(source, None)

    def _prune(self, bucket: _Bucket, now: float) -> None:
        cutoff = now - self._window
        bucket.failures = [
            (stamp, origin) for stamp, origin in bucket.failures if stamp > cutoff
        ]

    def _make_room(self) -> None:
        """Bound memory: drop the oldest keys when the map grows too large."""
        while self._buckets and len(self._buckets) >= self._max_keys:
            self._buckets.pop(next(iter(self._buckets)), None)


# Policy: targeted guessing against one account vs. spraying from one address.
# One source may fail EMAIL_MAX_FAILURES_PER_SOURCE times for an account and is
# then refused; the account-wide lockout needs failures from
# EMAIL_LOCKOUT_MIN_SOURCES distinct sources, so one connection can never lock a
# known user out.
EMAIL_MAX_FAILURES = 5
EMAIL_MAX_FAILURES_PER_SOURCE = 5
EMAIL_LOCKOUT_MIN_SOURCES = 3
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
        per_source_max_failures=EMAIL_MAX_FAILURES_PER_SOURCE,
        lockout_min_sources=EMAIL_LOCKOUT_MIN_SOURCES,
    )


def build_ip_throttle(clock: Callable[[], float] = time.monotonic) -> LoginThrottle:
    return LoginThrottle(
        max_failures=IP_MAX_FAILURES,
        window_seconds=IP_WINDOW_SECONDS,
        lockout_seconds=IP_LOCKOUT_SECONDS,
        clock=clock,
    )
