"""Client portal (read-only views for clients)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import get_current_user, get_store, viewer_or_above
from ..exceptions import not_found
from ..models.schemas import AnalyticsOut, PipelineOut, RevenueBlockOut

router = APIRouter()


@router.get("/analytics/pipeline", response_model=PipelineOut)
def get_pipeline_analytics(
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    overview = store.pipeline_overview()
    stage_map = {
        s["stage"]: {"stage": s["stage"], "count": s["count"], "value_by_stage": 0}
        for s in overview["stages"]
    }
    for row in store.connection.execute("SELECT * FROM prospects ORDER BY id").fetchall():
        try:
            val = int(row["fit_score"] or 0)
        except (TypeError, ValueError):
            val = 0
        status = row["lead_status"] or "new"
        entry = stage_map.setdefault(status, {"stage": status, "count": 0, "value_by_stage": 0})
        entry["count"] += 1
        entry["value_by_stage"] += val
    return {
        "stages": list(stage_map.values()),
        "total_prospects": overview["total_prospects"],
        "total_active": overview["total_active"],
        "total_value": overview["total_value"],
    }


@router.get("/analytics/revenue", response_model=list[RevenueBlockOut])
def get_revenue_analytics(
    _: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    return store.revenue_overview()


def now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
