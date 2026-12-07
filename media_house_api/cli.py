"""Run the durable autonomous job worker.

Examples::

    .venv/bin/python -m media_house_api.cli worker --once
    .venv/bin/python -m media_house_api.cli worker --poll-seconds 5
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from media_house.store import MediaHouseStore

from .config import load_production_settings, load_settings
from .db import AuthStore
from .jobs import JobStore
from .throttle import build_email_throttle, build_ip_throttle
from .worker import JobContext, run, run_once


def main() -> None:
    parser = argparse.ArgumentParser(description="Media House autonomous job worker")
    sub = parser.add_subparsers(dest="command", required=True)
    worker = sub.add_parser("worker", help="run queued autonomous jobs")
    worker.add_argument("--once", action="store_true", help="process at most one job and exit")
    worker.add_argument("--max-jobs", type=int, help="stop after this many jobs")
    worker.add_argument("--poll-seconds", type=float, default=1.0)
    worker.add_argument("--stale-seconds", type=int, default=300)
    worker.add_argument(
        "--production",
        action="store_true",
        help="validate production settings (same checks as the API) before starting",
    )
    args = parser.parse_args()
    if args.command != "worker":
        parser.error("unsupported command")
    # The worker writes the same databases and sends the same outreach as the
    # API, so in production it fails closed on the same configuration instead
    # of quietly running with development defaults.
    settings = load_production_settings() if args.production else load_settings()
    Path(settings.jobs_database_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    context = JobContext(
        jobs=JobStore(settings.jobs_database_path, stale_seconds=args.stale_seconds),
        store=MediaHouseStore(settings.database_path),
        auth=AuthStore(settings.auth_database_path),
        login_email_throttle=build_email_throttle(settings.auth_database_path),
        login_ip_throttle=build_ip_throttle(settings.auth_database_path),
        settings=settings,
    )
    if args.once:
        run_once(context)
    else:
        run(context, poll_seconds=args.poll_seconds, max_jobs=args.max_jobs)


if __name__ == "__main__":
    main()
