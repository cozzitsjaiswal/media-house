"""Audit and tenant-level event endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_auth, get_current_user, get_store, viewer_or_above
from ..models.schemas import AuditOut

router = APIRouter()


@router.get("/audit-events", response_model=list[AuditOut])
def list_audit_events(
    action: str | None = Query(default=None, alias="action"),
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[AuditOut]:
    events = store.list_audit_events(action=action) if action else store.list_audit_events()
    return [
        AuditOut(
            id=e["id"],
            actor=e["actor"],
            action=e["action"],
            object_type=e["object_type"],
            object_id=e["object_id"],
            occurred_at=e["occurred_at"],
            metadata=e["metadata"],
            send_performed=bool(e["send_performed"]),
        )
        for e in events
    ]
