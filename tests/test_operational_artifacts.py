"""The operational artifacts an operator relies on must stay true in the repo.

These guard the deploy/ops surface the same way the API tests guard behaviour:
a scheduled backup unit that points at a script that no longer exists, or a
fly.toml that lost its health check, fails here instead of in production.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import sqlite3
import sys
import time
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from media_house.install_backup import restore_install  # noqa: E402
from media_house.store import MediaHouseStore  # noqa: E402
from media_house.errors import ValidationError  # noqa: E402
from media_house_api.config import (  # noqa: E402
    Settings,
    load_production_settings,
    load_settings,
)
from media_house_api.main import create_app_for_prod  # noqa: E402
from media_house_api.db import AuthStore  # noqa: E402
from media_house_api.jobs import JobStore  # noqa: E402
from media_house_api.main import create_app  # noqa: E402

ADMIN_PASSWORD = "test-admin-pass"


def _load_scheduled_backup():
    spec = importlib.util.spec_from_file_location(
        "scheduled_backup", REPO / "scripts" / "scheduled_backup.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _count(path: str, table: str) -> int:
    with sqlite3.connect(path) as connection:
        return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_fly_toml_has_a_health_check_on_health():
    config = tomllib.loads((REPO / "fly.toml").read_text())
    checks = config["http_service"]["checks"]
    assert any(
        check["path"] == "/health" and check["method"] == "GET" for check in checks
    ), "fly.toml must probe /health or the platform only knows the VM booted"


def test_backup_units_are_in_the_repo_and_scheduled():
    service = (REPO / "deploy/systemd/media-house-backup.service").read_text()
    timer = (REPO / "deploy/systemd/media-house-backup.timer").read_text()

    assert "scripts/scheduled_backup.py" in service
    assert "MEDIA_HOUSE_BACKUPS_DIR" in service
    assert "OnCalendar=" in timer
    assert "Persistent=true" in timer
    # The unit documents itself with the runbook, so that file must exist.
    documented = service.split("Documentation=file://%h/media-house/", 1)[1].splitlines()[0]
    assert (REPO / documented).is_file()


def test_runbook_matches_the_restore_and_promote_layout():
    """The runbook must name the files ``restore`` and the live install use.

    ``restore`` writes components under their canonical names, so the CRM comes
    back as ``crm.sqlite3`` and the live install reads ``.media_house/``; a
    runbook showing ``media_house.sqlite3`` in the restore directory sends the
    operator to a file that was never created.
    """
    runbook = (REPO / "docs/operations/backup-restore.md").read_text()

    assert '.venv/bin/media-house restore "$SNAP" "$DEST"' in runbook
    assert 'restored / "crm.sqlite3"' in runbook
    assert ".media_house/media_house.sqlite3" in runbook
    assert "/tmp/media-house-restore/media_house.sqlite3" not in runbook
    # The documented primary method must work without the sqlite3 shell.
    assert '.venv/bin/python - "$DEST"' in runbook
    assert 'sqlite3 "$DEST' not in runbook


def test_snapshot_location_agrees_and_avoids_container_storage():
    """fly.toml, the image, the host unit and the docs must point one way.

    A relative default inside the container writes snapshots into the writable
    layer and loses them on restart, so every layer pins a path on the volume.
    """
    fly = tomllib.loads((REPO / "fly.toml").read_text())
    dockerfile = (REPO / "Dockerfile").read_text()
    unit = (REPO / "deploy/systemd/media-house-backup.service").read_text()
    runbook = (REPO / "docs/operations/backup-restore.md").read_text()

    fly_backups = fly["env"]["MEDIA_HOUSE_BACKUPS_DIR"]
    assert fly["mounts"][0]["destination"] == "/data"
    assert fly_backups == "/data/.media_house/backups"
    assert "MEDIA_HOUSE_BACKUPS_DIR=/data/.media_house/backups" in dockerfile
    assert (
        "MEDIA_HOUSE_BACKUPS_DIR=%h/media-house/.media_house/backups" in unit
    ), "the host unit must pin the same .media_house/backups layout"
    assert fly_backups.endswith("/.media_house/backups")
    # Nobody should assume the image takes scheduled snapshots.
    assert "no scheduler" in runbook


def test_scheduled_backup_snapshot_restores_with_data_intact(tmp_path, monkeypatch):
    db = tmp_path / "media.sqlite3"
    auth_db = tmp_path / "auth.sqlite3"
    jobs_db = tmp_path / "jobs.sqlite3"
    backups = tmp_path / "backups"
    for name, value in (
        ("MEDIA_HOUSE_DB", db),
        ("MEDIA_HOUSE_AUTH_DB", auth_db),
        ("MEDIA_HOUSE_JOBS_DB", jobs_db),
        ("MEDIA_HOUSE_BACKUPS_DIR", backups),
    ):
        monkeypatch.setenv(name, str(value))

    store = MediaHouseStore(str(db))
    auth = AuthStore(str(auth_db))
    jobs = JobStore(str(jobs_db))
    try:
        auth.create_user(
            email="admin@local",
            password=ADMIN_PASSWORD,
            name="Admin",
            role="admin",
            company_id=None,
        )
    finally:
        store.close()
        auth.close()
        jobs.close()

    module = _load_scheduled_backup()
    assert module.main([]) == 0

    snapshots = [entry for entry in backups.iterdir() if entry.is_dir()]
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert (snapshot / "manifest.json").is_file()
    # The stores run in WAL mode, so a copy must be folded back into one file:
    # the runbook promotes by copying only the .sqlite3 files, and frames left
    # in a -wal would be silently dropped.
    assert {entry.name for entry in snapshot.iterdir()} == {
        "crm.sqlite3",
        "auth.sqlite3",
        "jobs.sqlite3",
        "manifest.json",
    }

    restored = restore_install(snapshot, tmp_path / "restored")
    assert not [
        entry.name
        for entry in (tmp_path / "restored").iterdir()
        if entry.name.endswith(("-wal", "-shm"))
    ], "a restored database must be a single self-contained file"
    assert restored["restored"] is True
    assert set(restored["components"]) == {"crm", "auth", "jobs"}

    assert _count(str(db), "companies") == _count(
        restored["components"]["crm"]["path"], "companies"
    )
    assert _count(str(auth_db), "users") == _count(
        restored["components"]["auth"]["path"], "users"
    )
    assert _count(str(auth_db), "users") >= 1

    # readiness reads the same directory: a fresh snapshot must clear "stale".
    app = create_app(
        Settings(
            database_path=str(db),
            auth_database_path=str(auth_db),
            jobs_database_path=str(jobs_db),
            backups_dir=str(backups),
            cors_origins="*",
            admin_password=ADMIN_PASSWORD,
        )
    )
    client = TestClient(app)
    token = client.post(
        "/api/auth/login", json={"email": "admin@local", "password": ADMIN_PASSWORD}
    ).json()["token"]
    payload = client.get(
        "/api/admin/readiness", headers={"Authorization": f"Bearer {token}"}
    ).json()
    assert payload["checks"]["backup"]["stale"] is False
    assert payload["checks"]["backup"]["snapshot"] == snapshot.name


def test_prune_keeps_the_newest_three(tmp_path):
    module = _load_scheduled_backup()
    now = time.time()
    for index in range(6):
        snapshot = tmp_path / f"snap{index}"
        snapshot.mkdir()
        (snapshot / "manifest.json").write_text("{}")
        stamp = now - (index + 1) * 86400
        os.utime(snapshot, (stamp, stamp))

    removed = module.prune(tmp_path, keep_seconds=1)

    remaining = sorted(entry.name for entry in tmp_path.iterdir())
    assert remaining == ["snap0", "snap1", "snap2"]
    assert sorted(removed) == ["snap3", "snap4", "snap5"]


def test_service_units_are_tracked_and_keep_secrets_out_of_the_unit():
    """The deployment must be rebuildable from the repo, without leaking a secret.

    The units used to exist only on one host, with the admin password inline.
    A unit file is world-readable, so the credential is moved to an owner-only
    ``EnvironmentFile`` and the unit only names the file.
    """
    units = {
        name: (REPO / "deploy/systemd" / name).read_text()
        for name in ("media-house-api.service", "media-house-job-worker.service")
    }

    for name, unit in units.items():
        assert (
            "EnvironmentFile=%h/media-house/.media_house/media-house.env" in unit
        ), name
        assert "MEDIA_HOUSE_ADMIN_PASSWORD=" not in unit, f"{name} embeds a secret"
        assert "WorkingDirectory=%h/media-house" in unit, name

    # The live units must start through the production entry points: the dev
    # factory accepts the development defaults that production rejects.
    assert "media_house_api.main:create_app_for_prod --factory" in units[
        "media-house-api.service"
    ]
    assert "media_house_api.cli worker" in units["media-house-job-worker.service"]
    assert "--production" in units["media-house-job-worker.service"]


PRODUCTION_ENV = {
    "MEDIA_HOUSE_SECRET_KEY": "a-strong-rotated-key",
    "MEDIA_HOUSE_CORS_ORIGINS": "https://media.example",
    "MEDIA_HOUSE_ADMIN_PASSWORD": "Test-Admin-Password-1!",
    "MEDIA_HOUSE_WEBHOOK_SECRET": "webhook-secret",
    "MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET": "payment-secret",
}


def _production_environment(tmp_path, monkeypatch, **overrides):
    """Point every production variable at this test, overriding selectively."""
    values = {
        **PRODUCTION_ENV,
        "MEDIA_HOUSE_DB": str(tmp_path / "crm.sqlite3"),
        "MEDIA_HOUSE_AUTH_DB": str(tmp_path / "auth.sqlite3"),
        "MEDIA_HOUSE_JOBS_DB": str(tmp_path / "jobs.sqlite3"),
        "MEDIA_HOUSE_BACKUPS_DIR": str(tmp_path / "backups"),
        "MEDIA_HOUSE_BACKUP_MAX_AGE_HOURS": "12",
        "MEDIA_HOUSE_TRUSTED_PROXIES": "10.0.0.0/8",
        "MEDIA_HOUSE_OUTREACH_MODE": "live",
        "MEDIA_HOUSE_SMTP_HOST": "smtp.example",
        "MEDIA_HOUSE_SMTP_USERNAME": "sender@example.com",
        "MEDIA_HOUSE_SMTP_PASSWORD": "smtp-password",
        "MEDIA_HOUSE_SMTP_FROM": "sender@example.com",
        "MEDIA_HOUSE_OUTREACH_WEBHOOK_URL": "https://provider.example/hook",
        "MEDIA_HOUSE_OUTREACH_WEBHOOK_SECRET": "provider-secret",
    }
    for name in set(values) | set(PRODUCTION_ENV):
        monkeypatch.delenv(name, raising=False)
    values.update(overrides)
    for name, value in values.items():
        if value is not None:
            monkeypatch.setenv(name, value)
    return values


def test_production_settings_change_only_the_mode(tmp_path, monkeypatch):
    """Validation must see the real configuration, not a rebuilt subset.

    The factory used to construct a partial ``Settings``, which dropped the
    job/backup paths, the trusted proxies and the webhook and SMTP secrets. The
    result was a factory that rejected a correctly configured install and, if
    it had started, would have run outreach in ``dry_run`` regardless of the
    environment.
    """
    _production_environment(tmp_path, monkeypatch)

    loaded = load_settings()
    production = load_production_settings()

    assert production.production_mode is True
    assert production == dataclasses.replace(loaded, production_mode=True)
    # Named individually as well, so a field that stops being carried over is
    # obvious rather than a diff of equality.
    assert production.jobs_database_path == loaded.jobs_database_path
    assert production.backups_dir == loaded.backups_dir
    assert production.trusted_proxies == "10.0.0.0/8"
    assert production.webhook_secret == "webhook-secret"
    assert production.payment_webhook_secret == "payment-secret"
    assert production.outreach_mode == "live"
    assert production.smtp_password == "smtp-password"


def test_production_startup_fails_closed_without_webhook_secrets(tmp_path, monkeypatch):
    """A hint is useless if the check cannot see the variable it names."""
    _production_environment(
        tmp_path,
        monkeypatch,
        MEDIA_HOUSE_WEBHOOK_SECRET=None,
        MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET=None,
    )

    with pytest.raises(ValidationError) as caught:
        load_production_settings()
    assert "MEDIA_HOUSE_WEBHOOK_SECRET" in str(caught.value)


def test_production_startup_rejects_the_development_secret_key(tmp_path, monkeypatch):
    _production_environment(
        tmp_path, monkeypatch, MEDIA_HOUSE_SECRET_KEY="dev-only-change-me-before-prod"
    )

    with pytest.raises(ValidationError) as caught:
        load_production_settings()
    assert "MEDIA_HOUSE_SECRET_KEY" in str(caught.value)


def test_production_factory_builds_a_production_app(tmp_path, monkeypatch):
    """The factory the units start must build an app that knows it is production."""
    _production_environment(tmp_path, monkeypatch)

    app = create_app_for_prod()
    try:
        assert app.state.settings.production_mode is True
        client = TestClient(app)
        assert client.get("/health").status_code == 200
        token = client.post(
            "/api/auth/login",
            json={
                "email": "admin@local",
                "password": PRODUCTION_ENV["MEDIA_HOUSE_ADMIN_PASSWORD"],
            },
        ).json()["token"]
        readiness = client.get(
            "/api/admin/readiness", headers={"Authorization": f"Bearer {token}"}
        )
        assert readiness.status_code == 200
        assert readiness.json()["ready"] is True
    finally:
        app.state.store.close()
        app.state.auth.close()
        app.state.jobs.close()


def test_every_store_opens_with_wal_and_a_busy_timeout(tmp_path):
    """The API and the worker are separate writers on the same three files.

    Without WAL and a busy timeout the second writer gets SQLITE_BUSY at once,
    which surfaces as intermittent 500s rather than a visible configuration
    error, so every store is checked instead of trusting one shared import.
    """
    from media_house.sqlite_tuning import BUSY_TIMEOUT_MS

    stores = {
        "crm": MediaHouseStore(str(tmp_path / "crm.sqlite3")),
        "auth": AuthStore(str(tmp_path / "auth.sqlite3")),
        "jobs": JobStore(str(tmp_path / "jobs.sqlite3")),
    }
    try:
        for kind, store in stores.items():
            with_subtest = kind
            assert (
                store.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            ), with_subtest
            assert (
                store.connection.execute("PRAGMA busy_timeout").fetchone()[0]
                == BUSY_TIMEOUT_MS
            ), with_subtest
    finally:
        for store in stores.values():
            store.close()


def test_a_crm_only_backup_is_a_single_file(tmp_path):
    """``backup --scope crm`` must not leave the copy's recent frames in a log."""
    store = MediaHouseStore(str(tmp_path / "crm.sqlite3"))
    target = tmp_path / "crm-copy.sqlite3"
    try:
        store.backup(target)
    finally:
        store.close()

    assert target.is_file()
    assert not target.with_name(target.name + "-wal").exists()
    assert not target.with_name(target.name + "-shm").exists()
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        ).fetchone()[0] > 0


def test_an_in_memory_store_is_opened_without_wal(tmp_path):
    """An in-memory database has no file, so WAL is skipped rather than failing."""
    store = MediaHouseStore(":memory:")
    try:
        assert store.connection.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
        assert store.write_probe().writable is True
    finally:
        store.close()
