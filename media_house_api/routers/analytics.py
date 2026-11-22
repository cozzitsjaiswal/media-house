"""Client portal (read-only views for clients)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from media_house.store import MediaHouseStore

from ..config import Settings
from ..deps import company_scope, get_current_user, get_store, viewer_or_above
from ..models.schemas import AnalyticsOut, PipelineOut, RevenueBlockOut

router = APIRouter()


@router.get("/analytics/pipeline", response_model=PipelineOut)
def get_pipeline_analytics(
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> dict:
    return store.pipeline_overview(company_id=company_scope(current))


@router.get("/analytics/revenue", response_model=list[RevenueBlockOut])
def get_revenue_analytics(
    current: dict = Depends(viewer_or_above()),
    store: MediaHouseStore = Depends(get_store),
) -> list[dict]:
    return store.revenue_overview(company_id=company_scope(current))


def now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
