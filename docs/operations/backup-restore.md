# Backup and restore runbook

An install is three SQLite files: the CRM (`media_house.sqlite3`), identities and
sessions (`auth.sqlite3`) and the job queue (`jobs.sqlite3`). A snapshot of only
the CRM cannot sign anyone in and cannot resume queued work, so the backup unit
always captures the install as a set. The unit below does not assume where the
files are: it asks the app, using the same `Settings` the API reads.

## Prerequisites

Only the repository's own virtualenv is required — every command here runs with
`.venv/bin/python` from `~/media-house`. The `sqlite3` shell is **optional**: if
it is installed you can run the same `SELECT count(*)` queries with it, and this
host does not have it. Scheduling a snapshot also needs a running user systemd
instance (`systemctl --user`), which a normal login session provides.

## Where snapshots live

```
host (systemd unit)  ~/media-house/.media_house/backups   # pinned by the unit
container image      /data/.media_house/backups           # Dockerfile + fly.toml
```

Both are `<data root>/.media_house/backups`: on the host the data root is the
checkout, in the image it is the mounted `/data` volume. Setting
`MEDIA_HOUSE_BACKUPS_DIR` moves the host location, and both units and the API
must then be given the same value.

The container image has **no scheduler** — its entrypoint is uvicorn and
nothing else — so there are no automatic snapshots on Fly. The scheduled backup
in this repo is a host mechanism (systemd); a snapshot taken inside the
container by hand lands on `/data` thanks to `MEDIA_HOUSE_BACKUPS_DIR` and
survives restarts, but nothing takes one for you, and readiness on Fly will
therefore report `stale: true` until you do.

`GET /api/admin/readiness` inspects `MEDIA_HOUSE_BACKUPS_DIR` (default
`.media_house/backups`). Its `checks.backup` block reports `snapshot`,
`age_seconds` and `stale`; `stale` turns true once the newest snapshot is older
than `MEDIA_HOUSE_BACKUP_MAX_AGE_HOURS` (default 48h).

## Scheduled snapshots

Tracked in this repo, installed into the user systemd instance:

```
mkdir -p ~/.config/systemd/user
install -m 0644 deploy/systemd/media-house-backup.service ~/.config/systemd/user/
install -m 0644 deploy/systemd/media-house-backup.timer   ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now media-house-backup.timer
```

Verify the schedule and take one run immediately:

```
systemctl --user list-timers media-house-backup.timer
systemctl --user start media-house-backup.service
journalctl --user -u media-house-backup.service -n 30 --no-pager
```

The timer fires nightly at 02:30 with up to 15 minutes of spread, and
`Persistent=true` catches up a run missed while the machine was off. Each run
writes `.media_house/backups/<UTC timestamp>/` containing `crm.sqlite3`,
`auth.sqlite3`, `jobs.sqlite3` and `manifest.json`, then prunes snapshots older
than twice the staleness window while always keeping the newest three. A
database that was never written to has no file in the snapshot, and the
manifest records it as `"present": false`.

Run it by hand the same way:

```
cd ~/media-house
.venv/bin/python scripts/scheduled_backup.py
.venv/bin/python scripts/scheduled_backup.py --dry-run   # print the plan only
```

The unit pins only `MEDIA_HOUSE_BACKUPS_DIR`; the database paths come from the
same `Settings` the API reads, so the two cannot disagree about which files are
being backed up. If this install keeps its data somewhere else, set
`MEDIA_HOUSE_DB`, `MEDIA_HOUSE_AUTH_DB`, `MEDIA_HOUSE_JOBS_DB` and
`MEDIA_HOUSE_BACKUPS_DIR` in an `EnvironmentFile` and reference it from both
units with `EnvironmentFile=%h/media-house/.env.backup` (mode 0600).

## Restore a snapshot (never over the live files)

`restore` writes into a NEW directory and refuses to overwrite an existing
database, so the live install keeps running while you verify. Pick a
destination that does not exist yet:

```
cd ~/media-house
SNAP=$(ls -1dt .media_house/backups/*/ | head -1)
DEST=/tmp/media-house-restore-$(date +%Y%m%dT%H%M%S)
echo "$SNAP -> $DEST"
.venv/bin/media-house restore "$SNAP" "$DEST"
```

The components come out under their canonical names — `crm.sqlite3`,
`auth.sqlite3`, `jobs.sqlite3`, never `media_house.sqlite3` — and the manifest
stays in the snapshot directory, not in the restore directory. `restore` runs
`PRAGMA integrity_check` on every file and applies owner-only mode. Confirm the
data is actually there and compare it with the live install (this is the whole
verification step; no other tooling needed):

```
.venv/bin/python - "$DEST" <<'PY'
import sqlite3, sys
from pathlib import Path

restored = Path(sys.argv[1])
live = Path(".media_house")
layout = {
    "restored": (restored / "crm.sqlite3", restored / "auth.sqlite3", restored / "jobs.sqlite3"),
    "live": (live / "media_house.sqlite3", live / "auth.sqlite3", live / "jobs.sqlite3"),
}
checks = (("companies", 0), ("prospects", 0), ("users", 1), ("jobs", 2))
for label, paths in layout.items():
    for table, index in checks:
        db = sqlite3.connect(paths[index])
        try:
            total = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        finally:
            db.close()
        print(f"{label:8} {table:10} {total}")
PY
```

Each table must print the same number for `restored` and `live`. Then look at
what the snapshot claims it contains:

```
cat "$SNAP/manifest.json"
```

## Promote a verified restore

Do this with the API and job worker stopped so nothing writes during the swap.
The commands assume the default `.media_house/` locations; adjust if this
install sets `MEDIA_HOUSE_DB` and friends.

```
systemctl --user stop media-house-api.service media-house-job-worker.service
cd ~/media-house
mkdir -p .media_house/pre-restore
# The stores run in WAL mode, so a clean shutdown checkpoints the log and
# removes it. A crash can leave -wal/-shm behind, and a stale sidecar must
# never sit next to a freshly restored database.
rm -f .media_house/*.sqlite3-wal .media_house/*.sqlite3-shm
mv .media_house/media_house.sqlite3 .media_house/auth.sqlite3 .media_house/jobs.sqlite3 .media_house/pre-restore/
cp "$DEST/crm.sqlite3"  .media_house/media_house.sqlite3
cp "$DEST/auth.sqlite3" .media_house/auth.sqlite3
cp "$DEST/jobs.sqlite3" .media_house/jobs.sqlite3
chmod 600 .media_house/media_house.sqlite3 .media_house/auth.sqlite3 .media_house/jobs.sqlite3
systemctl --user start media-house-api.service media-house-job-worker.service
curl -s http://127.0.0.1:8011/health
```

Keep `.media_house/pre-restore/` until the restore has been signed into and
used; it is the undo button.

## Prove readiness sees it

```
TOKEN=$(curl -s -X POST http://127.0.0.1:8011/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@local","password":"<admin password>"}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["token"])')
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8011/api/admin/readiness \
  | .venv/bin/python -m json.tool
```

`checks.backup.stale` must be `false` and `checks.backup.snapshot` must name the
snapshot just written. If it is still true, the API and the backup unit are
looking at different directories: compare the resolved settings with

```
systemctl --user show media-house-api.service -p Environment -p EnvironmentFiles -p WorkingDirectory
systemctl --user show media-house-backup.service -p Environment -p WorkingDirectory
```

The API sets no override, so it uses `.media_house/backups` under its
`WorkingDirectory`, and the backup unit pins the same absolute path. A mismatch
there — not a failed backup — is the usual cause of a stuck `stale: true`.
