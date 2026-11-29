"""Audit and tenant-level event endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import company_scope, get_auth, get_current_user, get_store, viewer_or_above
from ..exceptions import forbidden
from ..models.schemas import AuditOut
from ..pagination import PageParams, page_params, paginate

router = APIRouter()


@router.get("/audit-events")
def list_audit_events(
    action: str | None = Query(default=None, alias="action"),
    page: PageParams = Depends(page_params),
    paginated: bool = Query(default=False),
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict | list[dict]:
    """Install-wide CRM audit feed, owner only.

    ``paginated=true`` adds ``next_cursor``/``has_more`` metadata; the default
    keeps the original array. Rows carry no company attribution, so a scoped
    caller is refused exactly as before.
    """
    # Audit rows are install-wide and carry no company attribution, so a
    # company-scoped caller must not read them: only the unscoped owner may.
    if company_scope(current) is not None:
        raise forbidden("cross_tenant_scope", "audit events are install-wide")
    events = store.list_audit_events(
        action=action, limit=page.limit + 1, after=page.after
    )
    items = [
        AuditOut(
            id=e["id"],
            actor=e["actor"],
            action=e["action"],
            object_type=e["object_type"],
            object_id=e["object_id"],
            occurred_at=e["occurred_at"],
            metadata=e["metadata"],
            send_performed=bool(e["send_performed"]),
        ).model_dump()
        for e in events
    ]
    result = paginate(items, limit=page.limit)
    return result if paginated else result["items"]
