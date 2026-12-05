"""Health and core endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_auth, get_current_user, get_store, viewer_or_above
from ..exceptions import bad_request

router = APIRouter()


@router.get("/health", status_code=200)
def health(*, db_path: str = "") -> dict:
    return {
        "service": "Media House API",
        "status": "ok",
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "database": db_path or "configured",
    }
