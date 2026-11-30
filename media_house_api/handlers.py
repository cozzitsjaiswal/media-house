"""Real Phase 2 job handlers built on the existing media_house modules."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from media_house.discovery import BoundingBox, CategoryFilter, DiscoveryConfig
from media_house.discovery.config import DEFAULT_ENDPOINT
from media_house.discovery.integration import import_discovery
from media_house.discovery.overpass import DiscoveryResult, discover, load_result
from media_house.errors import NotFoundError, ValidationError
from media_house.normalization import normalize_token
from media_house.store import MediaHouseStore
from media_house.timeutil import parse_utc_timestamp

from .db import AuthStore
from .throttle import LoginThrottle

# Discovery is operator-authorized because each job may make one Overpass POST.
# The queued job is that explicit authorization; no second approval token exists.
DISCOVERER = "autonomous-discovery-job"


def discover_leads(
    payload: dict[str, Any],
    *,
    store: MediaHouseStore,
    discoverer: Callable[..., DiscoveryResult] = discover,
) -> dict[str, Any]:
    """Run bounded OSM discovery, then normalize/score/dedupe/upsert prospects.

    ``result_file`` uses the existing discovery JSON adapter, so file-backed
    jobs are offline. Without it, exactly one network POST is permitted by the
    queued operator's authorization. All import logic remains in
    ``import_discovery`` / ``MediaHouseStore.import_csv``.
    """
    if isinstance(payload.get("result_file"), str):
        result = load_result(Path(payload["result_file"]))
    else:
        config = DiscoveryConfig(
            bbox=BoundingBox.parse(payload["bbox"]),
            geography=payload["geography"],
            filters=tuple(CategoryFilter.parse(item) for item in payload["filters"]),
            max_results=int(payload.get("max_results", 25)),
            endpoint=payload.get("endpoint", DEFAULT_ENDPOINT),
            timeout=int(payload.get("timeout", 25)),
            cache_dir=Path(payload.get("cache_dir", ".media_house/discovery-cache")),
            cache_ttl=int(payload.get("cache_ttl", 86400)),
        )
        result = discoverer(config, confirm_network=True)
    summary = import_discovery(result, store.database, confirm_import=True, researcher=DISCOVERER)
    counts = summary["counts"]
    return {
        "result": result.as_dict(),
        "send_performed": False,
        "geography": result.plan.config.geography,
        "discovered": counts["discovered"],
        "new_leads": counts["new_leads"],
        "duplicate_records": counts["duplicate_records"],
        "store_import": summary["store_import"],
    }


def prepare_outreach_drafts(
    payload: dict[str, Any],
    *,
    store: MediaHouseStore,
    company_id: int | None,
) -> dict[str, Any]:
    """Draft outreach for eligible scored prospects, never sending or approving."""
    limit = int(payload.get("limit", 25))
    if limit < 1:
        raise ValidationError("limit must be positive")
    existing = {draft["prospect_id"] for draft in store.list_drafts(company_id=company_id)}
    created: list[int] = []
    skipped: list[dict[str, Any]] = []
    for prospect in store.list_prospects(company_id=company_id):
        if len(created) >= limit:
            break
        if prospect["id"] in existing or normalize_token(prospect["verified_status"]) != "verified":
            continue
        permission = normalize_token(prospect["channel_permission_status"])
        if (
            prospect["opt_out"]
            or permission not in {"granted", "not_required_confirmed"}
            or normalize_token(prospect["contact_channel"]) in {"unknown", ""}
        ):
            skipped.append({"prospect_id": prospect["id"], "reason": "permission_unknown_or_denied"})
            continue
        if int(prospect["fit_score"]) > 0:
            channel = normalize_token(prospect["contact_channel"]) or "unknown"
            subject = f"Introduction to Media House for {prospect['company_name']}"
            content = (
                f"Hello {prospect['contact_name']},\n\n"
                f"Draft prepared from public source research about {prospect['company_name']} "
                f"in {prospect['region']}. Customer need is unconfirmed. A human must review "
                f"and approve this draft before any send.\n\nRegards,\nMedia House"
            )
            try:
                draft = store.create_outreach_draft(
                    prospect["id"],
                    channel=channel,
                    content=content,
                    subject=subject,
                    created_by=DISCOVERER,
                    company_id=company_id,
                )
            except (NotFoundError, ValidationError) as exc:
                skipped.append({"prospect_id": prospect["id"], "reason": str(exc)})
            else:
                created.append(draft["id"])
        else:
            skipped.append({"prospect_id": prospect["id"], "reason": "unscored"})
    return {
        "drafts_created": len(created),
        "draft_ids": created,
        "skipped": skipped,
        "send_performed": False,
        "approval_required": True,
    }


def prune_audit_logs(
    payload: dict[str, Any],
    *,
    auth: AuthStore,
    login_email_throttle: LoginThrottle,
    login_ip_throttle: LoginThrottle,
) -> dict[str, Any]:
    """Call the existing audit retention helpers with a validated cutoff."""
    before = parse_utc_timestamp(payload["before"], field_name="before")
    return {
        "before": before,
        "auth_rows_deleted": auth.prune_audit(before=before),
        "email_throttle_rows_deleted": login_email_throttle.prune_audit(before=before),
        "ip_throttle_rows_deleted": login_ip_throttle.prune_audit(before=before),
    }
