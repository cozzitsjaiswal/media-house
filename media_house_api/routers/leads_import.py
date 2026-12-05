"""Lead import (CSV) and readiness endpoints."""

from __future__ import annotations

import csv
import io
import os
import tempfile

from fastapi import APIRouter, Depends, File, UploadFile, status

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import company_scope, get_auth, get_current_user, get_store, operator_only
from ..exceptions import bad_request, forbidden

router = APIRouter()


@router.post("/leads/import", status_code=200)
def import_leads(
    file: UploadFile = File(..., description="Lead-pipeline CSV"),
    current: dict = Depends(operator_only()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    # An import upserts companies, i.e. it can create tenants, so it is limited
    # to the unscoped owner instead of writing across company boundaries.
    if company_scope(current) is not None:
        raise forbidden("cross_tenant_scope", "lead import is limited to the unscoped administrator")
    raw = file.file.read()
    if len(raw) > 1024 * 1024:
        raise bad_request("file_too_large", "CSV exceeds the 1 MiB limit")
    try:
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise bad_request("invalid_csv", "CSV has no header row")
        fd, path = tempfile.mkstemp(suffix=".csv")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            summary = store.import_csv(path, researcher=current["name"])
        finally:
            os.unlink(path)
    except Exception as exc:  # noqa: BLE001
        raise bad_request("invalid_csv", f"Could not parse CSV: {exc}")
    return summary.as_dict()
