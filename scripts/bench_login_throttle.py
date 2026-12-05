"""Measure what the durable sign-in throttle costs per attempt.

Now that reservations, failures and lockouts live in the auth database, every
sign-in writes to SQLite. This script times the work the API adds per attempt:
reserve and resolve both the email and the IP throttle.

Usage:
    .venv/bin/python scripts/bench_login_throttle.py [attempts]

It prints mean, p95 and max latency per attempt on a temporary database. The
numbers are for this machine only; use it to spot a regression, not as a
capacity plan.
"""

from __future__ import annotations

import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from media_house_api.throttle import (  # noqa: E402
    build_email_throttle,
    build_ip_throttle,
)

DEFAULT_ATTEMPTS = 500


def measure(label: str, operation, attempts: int) -> None:
    timings: list[float] = []
    for index in range(attempts):
        started = time.perf_counter()
        operation(index)
        timings.append((time.perf_counter() - started) * 1000)
    ordered = sorted(timings)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
    print(
        f"{label:<18} n={attempts:<5} "
        f"mean={statistics.mean(timings):6.3f} ms  "
        f"p95={p95:6.3f} ms  max={ordered[-1]:6.3f} ms"
    )


def main() -> None:
    attempts = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ATTEMPTS
    with tempfile.TemporaryDirectory() as tmp:
        database = str(Path(tmp) / "auth.sqlite3")
        email = build_email_throttle(database)
        ip = build_ip_throttle(database)
        try:

            def success(index: int) -> None:
                address = f"203.0.113.{index % 250}"
                subject = f"user{index}@local"
                email.reserve(subject, source=address)
                ip.reserve(address)
                email.clear(subject)
                ip.clear(address)

            def failure(index: int) -> None:
                # A distinct address and account per attempt keeps every
                # attempt on the counting path instead of a lockout refusal.
                address = f"198.51.100.{index % 250}"
                subject = f"fail{index}@local"
                email.reserve(subject, source=address)
                ip.reserve(address)
                email.record_failure(subject, source=address)
                ip.record_failure(address)

            measure("successful login", success, attempts)
            measure("failed login", failure, attempts)
        finally:
            email.close()
            ip.close()


if __name__ == "__main__":
    main()
