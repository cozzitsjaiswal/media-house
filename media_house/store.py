"""SQLite-backed prospect, source-evidence, scoring, and approval store."""

from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, TextIO

from .errors import (
    ApprovalError,
    NotFoundError,
    SelfBackupError,
    ValidationError,
)
from .normalization import (
    canonical_text,
    is_unknown,
    normalize_domain,
    normalize_name,
    normalize_region,
    normalize_token,
    validate_source_url,
)
from . import requirements as requirements_contract
from .permissions import DATABASE_FILE_MODE, ensure_owner_only
from .probe import WriteProbe, probe_write
from .sqlite_tuning import configure_connection, make_self_contained
from .scoring import SCORING_DISCLAIMER, calculate_fit_score
from .timeutil import parse_optional_utc_timestamp, parse_utc_timestamp, utc_now

# A company owns a prospect directly; every other tenant-scoped record is
# reached by composing this predicate along its ownership chain, so each chain
# is written once and cannot drift between callers.
PROSPECT_COMPANY_PREDICATE = (
    "prospect_id IN (SELECT id FROM prospects WHERE company_id = ?)"
)
PROPOSAL_COMPANY_PREDICATE = (
    f"proposal_id IN (SELECT id FROM proposals WHERE {PROSPECT_COMPANY_PREDICATE})"
)
ORDER_COMPANY_PREDICATE = (
    f"order_id IN (SELECT id FROM order_requests WHERE {PROSPECT_COMPANY_PREDICATE})"
)


def _where_clause(clauses: list[str]) -> str:
    """Render a WHERE clause from the collected predicates, or nothing."""
    return f" WHERE {' AND '.join(clauses)}" if clauses else ""


# Renewals reach their tenant through proposal -> prospect -> company.
RENEWAL_SELECT = (
    "SELECT r.*, c.name AS company_name FROM renewals r "
    "JOIN proposals p ON p.id = r.proposal_id "
    "LEFT JOIN prospects pr ON pr.id = p.prospect_id "
    "LEFT JOIN companies c ON c.id = pr.company_id"
)

CSV_COLUMNS = (
    "company_name",
    "website",
    "region",
    "industry",
    "source_url",
    "source_checked_at",
    "verified_status",
    "contact_name",
    "contact_role",
    "contact_channel",
    "contact_email",
    "contact_phone",
    "channel_permission_status",
    "fit_reason",
    "fit_confidence",
    "lead_status",
    "last_contact_at",
    "next_action",
    "next_action_due",
    "opt_out",
    "notes",
)

# These are the fields that must exist in a header.  Contact identity fields
# may be unknown, but the unknown must be written explicitly so an empty cell
# cannot be mistaken for permission or silently turned into fabricated data.
REQUIRED_COLUMNS = (
    "company_name",
    "region",
    "industry",
    "source_url",
    "source_checked_at",
    "verified_status",
    "contact_name",
    "contact_role",
    "contact_channel",
    "channel_permission_status",
    "fit_reason",
    "opt_out",
)

EXPORT_COLUMNS = CSV_COLUMNS + (
    "source_researcher",
    "source_evidence_count",
    "fit_score",
    "score_reasons",
)

PERMISSION_STATUSES = frozenset(
    {"granted", "not_required_confirmed", "unknown", "withdrawn", "blocked"}
)
MEETING_RECORDING_POLICIES = frozenset(
    {"not_recorded", "permission_granted", "permission_denied"}
)
MEETING_NOTES_PERMISSIONS = frozenset({"permission_granted", "not_required_confirmed"})
LEAD_STATUSES = frozenset(
    {
        "new",
        "researched",
        "qualified",
        "draft_ready",
        "outreach_draft",
        "approved_to_contact",
        "contacted",
        "replied",
        "meeting_booked",
        "discovery_complete",
        "proposal_draft",
        "proposal_sent",
        "negotiation",
        "won",
        "lost",
        "nurture",
        "suppressed",
        "withdrawn",
        "blocked",
        "opted_out",
        "unknown",
    }
)

_MACHINE_ACTOR_VALUES = frozenset({"", "unknown", "system", "automation", "automated", "ai", "agent", "bot"})
_MEETING_ADVANCEABLE_LEAD_STATUSES = frozenset(
    {
        "unknown",
        "new",
        "researched",
        "qualified",
        "draft_ready",
        "outreach_draft",
        "approved_to_contact",
        "contacted",
        "replied",
        "meeting_booked",
    }
)

DELIVERY_STATUSES = frozenset(
    {"queued", "dry_run", "sent", "delivered", "bounced", "failed", "blocked"}
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    website TEXT,
    normalized_domain TEXT,
    region TEXT NOT NULL,
    normalized_region TEXT NOT NULL,
    industry TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS companies_domain_unique
    ON companies(normalized_domain)
    WHERE normalized_domain IS NOT NULL AND normalized_domain <> '';
CREATE UNIQUE INDEX IF NOT EXISTS companies_name_region_unique
    ON companies(normalized_name, normalized_region)
    WHERE normalized_domain IS NULL OR normalized_domain = '';

CREATE TABLE IF NOT EXISTS prospects (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
    verified_status TEXT NOT NULL,
    fit_reason TEXT NOT NULL,
    fit_confidence REAL,
    fit_score INTEGER NOT NULL DEFAULT 0,
    score_reasons_json TEXT NOT NULL DEFAULT '[]',
    contact_name TEXT NOT NULL DEFAULT 'unknown',
    contact_role TEXT NOT NULL DEFAULT 'unknown',
    contact_channel TEXT NOT NULL DEFAULT 'unknown',
    channel_permission_status TEXT NOT NULL DEFAULT 'unknown',
    opt_out INTEGER CHECK (opt_out IN (0, 1) OR opt_out IS NULL),
    lead_status TEXT NOT NULL DEFAULT 'new',
    last_contact_at TEXT,
    next_action TEXT,
    next_action_due TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS prospects_status_index ON prospects(lead_status);

CREATE TABLE IF NOT EXISTS source_evidence (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    source_url TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    researcher TEXT NOT NULL,
    verified_status TEXT NOT NULL,
    fit_reason TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL,
    UNIQUE(prospect_id, source_url, observed_at, researcher)
);
CREATE INDEX IF NOT EXISTS source_evidence_prospect_index ON source_evidence(prospect_id);

CREATE TABLE IF NOT EXISTS requirements_meetings (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    meeting_at TEXT NOT NULL,
    notes TEXT NOT NULL,
    notes_permission TEXT NOT NULL CHECK (
        notes_permission IN ('permission_granted', 'not_required_confirmed')
    ),
    recording_policy TEXT NOT NULL CHECK (
        recording_policy IN ('not_recorded', 'permission_granted', 'permission_denied')
    ),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS requirements_meetings_prospect_index ON requirements_meetings(prospect_id);

CREATE TABLE IF NOT EXISTS requirements_documents (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE RESTRICT,
    meeting_id INTEGER NOT NULL REFERENCES requirements_meetings(id) ON DELETE RESTRICT,
    document_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('DRAFT', 'NEEDS_CLARIFICATION', 'READY_FOR_REVIEW', 'APPROVED', 'SUPERSEDED')
    ),
    content_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    approved_hash TEXT,
    supersedes_document_id INTEGER REFERENCES requirements_documents(id) ON DELETE RESTRICT,
    UNIQUE(meeting_id, document_version)
);
CREATE INDEX IF NOT EXISTS requirements_documents_prospect_index ON requirements_documents(prospect_id);
CREATE INDEX IF NOT EXISTS requirements_documents_meeting_index ON requirements_documents(meeting_id);

CREATE TRIGGER IF NOT EXISTS prevent_prospect_delete_with_requirements_history
BEFORE DELETE ON prospects
FOR EACH ROW
WHEN EXISTS (
    SELECT 1 FROM requirements_documents WHERE prospect_id = OLD.id
)
BEGIN
    SELECT RAISE(ABORT, 'cannot delete prospect with requirements history');
END;

CREATE TABLE IF NOT EXISTS outreach_drafts (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    channel TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL'
        CHECK (status = 'PENDING_APPROVAL'),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT,
    send_performed INTEGER NOT NULL DEFAULT 0 CHECK (send_performed = 0)
);
CREATE INDEX IF NOT EXISTS outreach_drafts_prospect_index ON outreach_drafts(prospect_id);

CREATE TABLE IF NOT EXISTS service_packages (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL,
    price_amount INTEGER NOT NULL CHECK (price_amount > 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    delivery_notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS service_packages_active_index ON service_packages(active);

CREATE TABLE IF NOT EXISTS order_requests (
    id INTEGER PRIMARY KEY,
    prospect_id INTEGER NOT NULL REFERENCES prospects(id) ON DELETE RESTRICT,
    package_id INTEGER NOT NULL REFERENCES service_packages(id) ON DELETE RESTRICT,
    package_name TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'REQUESTED'
        CHECK (status IN ('REQUESTED', 'CANCELLED')),
    requested_by TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS order_requests_prospect_index ON order_requests(prospect_id);
CREATE INDEX IF NOT EXISTS order_requests_status_index ON order_requests(status);

CREATE TABLE IF NOT EXISTS payment_requests (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES order_requests(id) ON DELETE RESTRICT,
    amount INTEGER NOT NULL CHECK (amount > 0),
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING_PROVIDER'
        CHECK (status = 'PENDING_PROVIDER'),
    provider_reference TEXT,
    payment_link TEXT,
    upi_uri TEXT,
    provider_call_performed INTEGER NOT NULL DEFAULT 0 CHECK (provider_call_performed = 0),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS payment_requests_order_index ON payment_requests(order_id);
CREATE TABLE IF NOT EXISTS client_requirements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prospect_id INTEGER REFERENCES prospects(id) ON DELETE SET NULL,
    client_json TEXT NOT NULL DEFAULT '',
    document_version INTEGER NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('DRAFT', 'NEEDS_CLARIFICATION', 'READY_FOR_REVIEW', 'APPROVED', 'SUPERSEDED')),
    approval_json TEXT NOT NULL DEFAULT '',
    body_json TEXT NOT NULL DEFAULT '',
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    send_performed INTEGER NOT NULL DEFAULT 0
        CHECK (send_performed = 0)
);
CREATE INDEX IF NOT EXISTS client_requirements_prospect_index ON client_requirements(prospect_id);
CREATE INDEX IF NOT EXISTS client_requirements_status_index ON client_requirements(status);
CREATE INDEX IF NOT EXISTS client_requirements_created_index ON client_requirements(created_at DESC);

CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER REFERENCES companies(id) ON DELETE SET NULL,
    prospect_id INTEGER REFERENCES prospects(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    scheduled_at TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    status TEXT NOT NULL
        CHECK (status IN ('SCHEDULED', 'COMPLETED', 'CANCELLED', 'NO_SHOW')),
    agenda TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    send_performed INTEGER NOT NULL DEFAULT 0
        CHECK (send_performed = 0)
);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prospect_id INTEGER REFERENCES prospects(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    client_json TEXT NOT NULL DEFAULT '',
    scope_json TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL
        CHECK (status IN ('DRAFT', 'READY_FOR_REVIEW', 'APPROVED', 'SENT', 'ACCEPTED', 'REJECTED', 'EXPIRED', 'WITHOUT_PREORDER', 'SUPERSEDED')),
    approval_json TEXT NOT NULL DEFAULT '',
    body_json TEXT NOT NULL DEFAULT '',
    content_hash TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    send_performed INTEGER NOT NULL DEFAULT 0
        CHECK (send_performed = 0)
);
CREATE INDEX IF NOT EXISTS proposals_prospect_index ON proposals(prospect_id);
CREATE INDEX IF NOT EXISTS proposals_status_index ON proposals(status);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'INR',
    status TEXT NOT NULL
        CHECK (status IN ('PENDING', 'PAID', 'FAILED')),
    payment_reference TEXT NOT NULL DEFAULT '',
    provider_call_performed INTEGER NOT NULL DEFAULT 0
       CHECK (provider_call_performed IN (0, 1)),
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    send_performed INTEGER NOT NULL DEFAULT 0
        CHECK (send_performed = 0)
);
CREATE INDEX IF NOT EXISTS invoices_proposal_index ON invoices(proposal_id);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    object_type TEXT NOT NULL,
    object_id INTEGER,
    occurred_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    send_performed INTEGER NOT NULL DEFAULT 0 CHECK (send_performed = 0)
);
CREATE INDEX IF NOT EXISTS audit_events_object_index
    ON audit_events(object_type, object_id);
CREATE INDEX IF NOT EXISTS audit_events_action_index
    ON audit_events(action, id);

CREATE TABLE IF NOT EXISTS support_tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('low', 'medium', 'high', 'urgent')),
    channel TEXT NOT NULL DEFAULT 'email',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'assigned', 'resolved', 'closed')),
    owner TEXT,
    created_by TEXT,
    company_id INTEGER REFERENCES companies(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS renewals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    expected_value INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'INR',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired', 'canceled', 'fulfilled')),
    renewal_due TEXT,
    support_scope TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS renewals_proposal_index ON renewals(proposal_id);
CREATE INDEX IF NOT EXISTS renewals_invoice_index ON renewals(invoice_id);

-- Phase 3: pluggable outreach delivery. One row per attempt to send an
-- approved draft. A partial unique index makes a successful send final, so an
-- approved draft can never be delivered twice.
CREATE TABLE IF NOT EXISTS outreach_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER REFERENCES companies(id) ON DELETE SET NULL,
    draft_id INTEGER NOT NULL REFERENCES outreach_drafts(id) ON DELETE CASCADE,
    prospect_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_message_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL
        CHECK (status IN ('queued', 'dry_run', 'sent', 'delivered', 'bounced', 'failed', 'blocked')),
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS outreach_deliveries_draft_index
    ON outreach_deliveries(draft_id);
CREATE INDEX IF NOT EXISTS outreach_deliveries_company_index
    ON outreach_deliveries(company_id);
CREATE UNIQUE INDEX IF NOT EXISTS outreach_deliveries_sent_once
    ON outreach_deliveries(draft_id)
    WHERE status IN ('sent', 'delivered');

-- Phase 3: inbound webhook ledger. The unique event id is the idempotency key
-- for outreach and payment events, so a provider retry is a no-op.
CREATE TABLE IF NOT EXISTS webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS audit_events_object_index
    ON audit_events(object_type, object_id);
CREATE INDEX IF NOT EXISTS audit_events_action_index
    ON audit_events(action, id);
"""


@dataclass(frozen=True)
class ParsedLead:
    """Validated values for one CSV row."""

    company_name: str
    website: str | None
    normalized_domain: str | None
    region: str
    industry: str
    source_url: str
    source_checked_at: str
    verified_status: str
    contact_name: str
    contact_role: str
    contact_channel: str
    channel_permission_status: str
    fit_reason: str
    fit_confidence: float | None
    lead_status: str | None
    last_contact_at: str | None
    next_action: str | None
    next_action_due: str | None
    opt_out: int | None
    notes: str
    contact_email: str = ""
    contact_phone: str = ""


@dataclass(frozen=True)
class ImportSummary:
    """Counts returned by an atomic CSV import."""

    rows_read: int
    companies_created: int
    companies_updated: int
    prospects_created: int
    prospects_updated: int
    source_evidence_added: int

    def as_dict(self) -> dict[str, int]:
        return {
            "rows_read": self.rows_read,
            "companies_created": self.companies_created,
            "companies_updated": self.companies_updated,
            "prospects_created": self.prospects_created,
            "prospects_updated": self.prospects_updated,
            "source_evidence_added": self.source_evidence_added,
        }


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _parse_opt_out(value: str | None, *, row_number: int) -> int | None:
    text = normalize_token(value)
    if not text:
        raise ValidationError(f"row {row_number}: opt_out must be explicit true, false, or unknown")
    if text in {"1", "true", "yes", "y", "opted_out", "opt_out"}:
        return 1
    if text in {"0", "false", "no", "n", "not_opted_out"}:
        return 0
    if text in {"unknown", "not_known", "not_provided", "not_available", "unclear", "na", "n_a"}:
        return None
    raise ValidationError(f"row {row_number}: opt_out must be true, false, or unknown")


def _parse_permission(value: str | None, *, row_number: int) -> str:
    text = normalize_token(value)
    if not text:
        raise ValidationError(
            f"row {row_number}: channel_permission_status must be explicit (use unknown when unresolved)"
        )
    aliases = {
        "not_required": "not_required_confirmed",
        "not_required_confirmed": "not_required_confirmed",
        "not_required_evidenced": "not_required_confirmed",
        "permitted": "granted",
        "opted_out": "withdrawn",
        "opt_out": "withdrawn",
    }
    result = aliases.get(text, text)
    if result not in PERMISSION_STATUSES:
        raise ValidationError(
            f"row {row_number}: unsupported channel_permission_status {value!r}; "
            "use granted, not_required_confirmed, blocked, withdrawn, or unknown"
        )
    return result


def _parse_contact_value(value: str | None, *, field_name: str, row_number: int) -> str:
    text = canonical_text(value)
    if not text:
        raise ValidationError(f"row {row_number}: {field_name} must be explicit (use unknown)")
    return "unknown" if is_unknown(text) else text


DEFAULT_SERVICE_PACKAGES = (
    {
        "name": "Digital Identity Package",
        "description": (
            "Mobile-friendly digital storefront; business profile and contact information; "
            "WhatsApp contact integration; basic digital presence audit"
        ),
        "price_amount": 4999,
        "currency": "INR",
        "delivery_notes": "Initial configurable package; not proof of purchase or delivery.",
    },
    {
        "name": "Growth Suite",
        "description": (
            "Digital storefront and enhanced business profile; WhatsApp ordering or enquiry funnel; "
            "Google Business Profile optimization assistance; lead capture and conversion tracking"
        ),
        "price_amount": 12999,
        "currency": "INR",
        "delivery_notes": "Initial configurable package; not proof of purchase or delivery.",
    },
)


def _parse_active(value: bool | str | int) -> int:
    if isinstance(value, bool):
        return int(value)
    text = normalize_token(str(value))
    if text in {"1", "true", "yes", "y", "active", "enabled"}:
        return 1
    if text in {"0", "false", "no", "n", "inactive", "disabled"}:
        return 0
    raise ValidationError("active must be true or false")


def _validate_money_amount(value: int | str, *, field_name: str = "price_amount") -> int:
    try:
        amount = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field_name} must be a positive integer amount") from exc
    if amount <= 0:
        raise ValidationError(f"{field_name} must be a positive integer amount")
    return amount


def _validate_currency(value: str | None) -> str:
    currency = normalize_token(value or "INR").upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValidationError("currency must be a three-letter ISO currency code")
    return currency


def _validate_human_actor(value: str | None, *, field_name: str) -> str:
    actor = canonical_text(value)
    if not actor or normalize_token(actor) in _MACHINE_ACTOR_VALUES:
        raise ValidationError(f"{field_name} must be a non-empty human actor")
    return actor


def _parse_row(row: Mapping[str, str | None], *, row_number: int) -> ParsedLead:
    def required(name: str) -> str:
        value = canonical_text(row.get(name))
        if not value:
            raise ValidationError(f"row {row_number}: {name} is required")
        return value

    company_name = required("company_name")
    region = required("region")
    industry = required("industry")
    fit_reason = required("fit_reason")
    source_url = validate_source_url(required("source_url"))

    try:
        source_checked_at = parse_utc_timestamp(required("source_checked_at"), field_name="source_checked_at")
    except ValueError as exc:
        raise ValidationError(f"row {row_number}: {exc}") from exc

    website = canonical_text(row.get("website")) or None
    try:
        normalized_domain = normalize_domain(website)
    except ValidationError as exc:
        raise ValidationError(f"row {row_number}: {exc}") from exc

    verified_status = normalize_token(required("verified_status"))
    if not verified_status:
        raise ValidationError(f"row {row_number}: verified_status is required")

    contact_channel = _parse_contact_value(
        row.get("contact_channel"), field_name="contact_channel", row_number=row_number
    )
    channel_permission_status = _parse_permission(row.get("channel_permission_status"), row_number=row_number)
    contact_name = _parse_contact_value(row.get("contact_name"), field_name="contact_name", row_number=row_number)
    contact_role = _parse_contact_value(row.get("contact_role"), field_name="contact_role", row_number=row_number)

    confidence_raw = canonical_text(row.get("fit_confidence"))
    if confidence_raw and not is_unknown(confidence_raw):
        try:
            fit_confidence = float(confidence_raw)
        except ValueError as exc:
            raise ValidationError(f"row {row_number}: fit_confidence must be a number from 0 to 1") from exc
        if not 0 <= fit_confidence <= 1:
            raise ValidationError(f"row {row_number}: fit_confidence must be between 0 and 1")
    else:
        fit_confidence = None

    lead_status_raw = normalize_token(row.get("lead_status"))
    lead_status: str | None = lead_status_raw or None
    if lead_status and lead_status not in LEAD_STATUSES:
        raise ValidationError(f"row {row_number}: unsupported lead_status {row.get('lead_status')!r}")

    try:
        last_contact_at = parse_optional_utc_timestamp(row.get("last_contact_at"), field_name="last_contact_at")
        next_action_due = parse_optional_utc_timestamp(row.get("next_action_due"), field_name="next_action_due")
    except ValueError as exc:
        raise ValidationError(f"row {row_number}: {exc}") from exc

    next_action = canonical_text(row.get("next_action")) or None
    notes = canonical_text(row.get("notes"))

    return ParsedLead(
        company_name=company_name,
        website=website,
        normalized_domain=normalized_domain,
        region=region,
        industry=industry,
        source_url=source_url,
        source_checked_at=source_checked_at,
        verified_status=verified_status,
        contact_name=contact_name,
        contact_role=contact_role,
        contact_channel=contact_channel,
        contact_email=canonical_text(row.get("contact_email")),
        contact_phone=canonical_text(row.get("contact_phone")),
        channel_permission_status=channel_permission_status,
        fit_reason=fit_reason,
        fit_confidence=fit_confidence,
        lead_status=lead_status,
        last_contact_at=last_contact_at,
        next_action=next_action,
        next_action_due=next_action_due,
        opt_out=_parse_opt_out(row.get("opt_out"), row_number=row_number),
        notes=notes,
    )


class MediaHouseStore:
    """Small local SQLite store for the first safe revenue-engine milestone."""

    def __init__(self, database: str | os.PathLike[str] = "media_house.sqlite3") -> None:
        self.database = str(database)
        if self.database not in {":memory:", ""}:
            Path(self.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            ensure_owner_only(self.database)
        self.connection = sqlite3.connect(self.database, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.isolation_level = None
        # WAL plus a wait on a held lock, so a write from this process and one
        # from the job worker queue instead of failing with SQLITE_BUSY.
        configure_connection(self.connection, database=self.database)
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)
        self._ensure_meetings_schema()
        self._ensure_support_tickets_schema()
        self._ensure_prospect_contact_schema()
        self._seed_default_service_packages()
        self.connection.commit()

    def _ensure_meetings_schema(self) -> None:
        """Attribute meetings to a company so history survives a prospect delete.

        Non-destructive: a database created before Phase 10B gets the nullable
        ``company_id`` column added, then backfilled from the meeting's prospect.
        A meeting whose prospect was already removed keeps a NULL company; it is
        never guessed into a tenant, so it stays out of every company listing and
        is not exposed through the API until an operator reconciles it.
        """
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(meetings)")}
        if not columns:
            return
        if "company_id" not in columns:
            self.connection.execute(
                "ALTER TABLE meetings ADD COLUMN company_id INTEGER REFERENCES companies(id) ON DELETE SET NULL"
            )
        self.connection.execute("CREATE INDEX IF NOT EXISTS meetings_company_index ON meetings(company_id)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS meetings_prospect_index ON meetings(prospect_id)")
        self.connection.execute(
            "UPDATE meetings SET company_id = "
            "(SELECT p.company_id FROM prospects p WHERE p.id = meetings.prospect_id) "
            "WHERE company_id IS NULL AND prospect_id IS NOT NULL"
        )
        self.connection.commit()

    def _ensure_support_tickets_schema(self) -> None:
        """Attribute support tickets to a company so tenants cannot read each other's.

        Non-destructive: an older database gets the nullable ``company_id``
        column added. Tickets carry no prospect link, so they cannot be
        backfilled; a legacy ticket keeps a NULL company, stays out of every
        company listing and is visible only to the unscoped owner.
        """
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(support_tickets)")}
        if not columns:
            return
        if "company_id" not in columns:
            self.connection.execute(
                "ALTER TABLE support_tickets ADD COLUMN company_id INTEGER REFERENCES companies(id) ON DELETE SET NULL"
            )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS support_tickets_company_index ON support_tickets(company_id)"
        )
        self.connection.commit()

    def _ensure_prospect_contact_schema(self) -> None:
        """Add explicit delivery destinations without touching existing rows.

        A prospect only carried a channel name, which is enough to decide
        eligibility but not enough to address a message. Both columns default
        to empty, so a prospect without a recorded address is not deliverable
        rather than guessed.
        """
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(prospects)")}
        if not columns:
            return
        if "contact_email" not in columns:
            self.connection.execute(
                "ALTER TABLE prospects ADD COLUMN contact_email TEXT NOT NULL DEFAULT ''"
            )
        if "contact_phone" not in columns:
            self.connection.execute(
                "ALTER TABLE prospects ADD COLUMN contact_phone TEXT NOT NULL DEFAULT ''"
            )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "MediaHouseStore":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def _read_csv(self, path: str | os.PathLike[str], *, researcher: str) -> list[ParsedLead]:
        actor = canonical_text(researcher)
        if not actor:
            raise ValidationError("researcher is required")

        parsed_rows: list[ParsedLead] = []
        errors: list[str] = []
        try:
            file_handle: TextIO
            with open(path, "r", encoding="utf-8-sig", newline="") as file_handle:
                reader = csv.DictReader(file_handle)
                fieldnames = reader.fieldnames or []
                missing = [column for column in REQUIRED_COLUMNS if column not in fieldnames]
                if missing:
                    raise ValidationError("CSV is missing required columns: " + ", ".join(missing))
                for row_number, row in enumerate(reader, start=2):
                    if None in row:
                        raise ValidationError(f"row {row_number}: CSV has more values than its header columns")
                    if row is None or all(not canonical_text(value) for value in row.values() if value is not None):
                        continue
                    try:
                        parsed_rows.append(_parse_row(row, row_number=row_number))
                    except ValidationError as exc:
                        errors.extend(exc.errors)
        except FileNotFoundError as exc:
            raise ValidationError(f"CSV file does not exist: {path}") from exc
        except csv.Error as exc:
            raise ValidationError(f"CSV could not be parsed: {exc}") from exc

        if errors:
            raise ValidationError("CSV validation failed", errors=errors)
        return parsed_rows

    def import_csv(self, path: str | os.PathLike[str], *, researcher: str) -> ImportSummary:
        """Validate all rows, then atomically upsert them and source evidence.

        Validation happens before the write transaction, so one invalid row
        cannot leave an earlier valid row partially imported.
        """

        rows = self._read_csv(path, researcher=researcher)
        actor = canonical_text(researcher)
        counts = {
            "companies_created": 0,
            "companies_updated": 0,
            "prospects_created": 0,
            "prospects_updated": 0,
            "source_evidence_added": 0,
        }
        with self._transaction():
            for lead in rows:
                company_id, company_created = self._upsert_company(lead)
                counts["companies_created" if company_created else "companies_updated"] += 1
                prospect_id, prospect_created = self._upsert_prospect(lead, company_id)
                counts["prospects_created" if prospect_created else "prospects_updated"] += 1
                evidence_cursor = self.connection.execute(
                    """
                    INSERT OR IGNORE INTO source_evidence
                        (prospect_id, source_url, observed_at, researcher,
                         verified_status, fit_reason, notes, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        prospect_id,
                        lead.source_url,
                        lead.source_checked_at,
                        actor,
                        lead.verified_status,
                        lead.fit_reason,
                        lead.notes,
                        utc_now(),
                    ),
                )
                counts["source_evidence_added"] += int(evidence_cursor.rowcount > 0)

            # A second source can change the explainable evidence count.  Re-score
            # once after all rows so duplicate rows in the same file are stable.
            for lead in rows:
                company = self._find_company(lead)
                if company is not None:
                    self._refresh_score(company["id"])

        return ImportSummary(rows_read=len(rows), **counts)

    def _find_company(self, lead: ParsedLead) -> sqlite3.Row | None:
        domain_match = None
        if lead.normalized_domain:
            domain_match = self.connection.execute(
                "SELECT * FROM companies WHERE normalized_domain = ?",
                (lead.normalized_domain,),
            ).fetchone()
        # An OSM object URL identifies an object, unlike a general directory
        # page. Retain that identity across discovery runs even if its name,
        # website or operator-supplied geography label changes. Conflicts need
        # human review, not an implicit company merge.
        if lead.verified_status == "discovered" and re.fullmatch(
            r"https://www\.openstreetmap\.org/(node|way|relation)/[1-9][0-9]{0,18}", lead.source_url
        ):
            source_matches = self.connection.execute(
                """
                SELECT DISTINCT c.* FROM companies c
                JOIN prospects p ON p.company_id = c.id
                JOIN source_evidence s ON s.prospect_id = p.id
                WHERE s.source_url = ? LIMIT 2
                """,
                (lead.source_url,),
            ).fetchall()
            if len(source_matches) > 1 or (
                source_matches and domain_match is not None and source_matches[0]["id"] != domain_match["id"]
            ):
                raise ValidationError(f"conflicting company identity for {lead.source_url}; review before importing")
            if source_matches:
                return source_matches[0]
        if lead.normalized_domain:
            return domain_match
        return self.connection.execute(
            """
            SELECT * FROM companies
            WHERE normalized_name = ? AND normalized_region = ?
            ORDER BY id LIMIT 1
            """,
            (normalize_name(lead.company_name), normalize_region(lead.region)),
        ).fetchone()

    def _upsert_company(self, lead: ParsedLead) -> tuple[int, bool]:
        existing = self._find_company(lead)
        now = utc_now()
        if existing is None:
            cursor = self.connection.execute(
                """
                INSERT INTO companies
                    (name, normalized_name, website, normalized_domain, region,
                     normalized_region, industry, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lead.company_name,
                    normalize_name(lead.company_name),
                    lead.website,
                    lead.normalized_domain,
                    lead.region,
                    normalize_region(lead.region),
                    lead.industry,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid), True

        self.connection.execute(
            """
            UPDATE companies
            SET name = ?, normalized_name = ?, website = COALESCE(?, website),
                normalized_domain = COALESCE(?, normalized_domain),
                region = ?, normalized_region = ?, industry = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                lead.company_name,
                normalize_name(lead.company_name),
                lead.website,
                lead.normalized_domain,
                lead.region,
                normalize_region(lead.region),
                lead.industry,
                now,
                existing["id"],
            ),
        )
        return int(existing["id"]), False

    def _upsert_prospect(self, lead: ParsedLead, company_id: int) -> tuple[int, bool]:
        existing_cursor = self.connection.execute(
            "SELECT * FROM prospects WHERE company_id = ?", (company_id,)
        )
        existing = existing_cursor.fetchone()
        now = utc_now()
        if existing is None:
            score = calculate_fit_score(
                region=lead.region,
                industry=lead.industry,
                verified_status=lead.verified_status,
                fit_reason=lead.fit_reason,
                source_evidence_count=1,
                website_present=lead.normalized_domain is not None,
                confidence=lead.fit_confidence,
            )
            cursor = self.connection.execute(
                """
                INSERT INTO prospects
                    (company_id, verified_status, fit_reason, fit_confidence,
                     fit_score, score_reasons_json, contact_name, contact_role,
                     contact_channel, contact_email, contact_phone,
                     channel_permission_status, opt_out,
                     lead_status, last_contact_at, next_action, next_action_due,
                     notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    company_id,
                    lead.verified_status,
                    lead.fit_reason,
                    lead.fit_confidence,
                    score.score,
                    json.dumps(list(score.reasons), ensure_ascii=False),
                    lead.contact_name,
                    lead.contact_role,
                    lead.contact_channel,
                    lead.contact_email,
                    lead.contact_phone,
                    lead.channel_permission_status,
                    lead.opt_out,
                    lead.lead_status or "new",
                    lead.last_contact_at,
                    lead.next_action,
                    lead.next_action_due,
                    lead.notes,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid), True

        current_opt_out = existing["opt_out"]
        if current_opt_out == 1 or lead.opt_out == 1:
            merged_opt_out: int | None = 1
        elif lead.opt_out is None:
            merged_opt_out = current_opt_out
        else:
            merged_opt_out = lead.opt_out

        # For ordinary imports, an unresolved channel or permission remains
        # unresolved rather than silently satisfying a later source row. OSM
        # discovery is handled separately below because its missing fields are
        # not a contact-permission decision at all.
        if lead.verified_status == "discovered":
            # An OSM discovery row is additional source evidence, not a new
            # contact-permission decision.  Do not erase a human-maintained
            # channel or permission merely because this source did not expose
            # one.  The new row still stores its own unknown values in the
            # source-evidence notes.
            merged_channel = self._merge_discovery_channel(existing["contact_channel"], lead.contact_channel)
            merged_permission = self._merge_discovery_permission(
                existing["channel_permission_status"], lead.channel_permission_status
            )
        else:
            merged_channel = self._merge_contact_channel(existing["contact_channel"], lead.contact_channel)
            merged_permission = self._merge_permission(existing["channel_permission_status"], lead.channel_permission_status)
        incoming_status = lead.lead_status
        merged_status = self._merge_lead_status(existing["lead_status"], incoming_status)
        merged_notes = self._merge_notes(existing["notes"], lead.notes)
        merged_verified_status = self._merge_verified_status(existing["verified_status"], lead.verified_status)
        if (
            lead.verified_status == "discovered"
            and normalize_token(existing["verified_status"]) not in {"", "unknown", "discovered"}
        ):
            # Discovery must not downgrade a verified record or replace a
            # conversation-backed fit rationale with a directory hypothesis.
            merged_fit_reason = existing["fit_reason"]
        else:
            merged_fit_reason = lead.fit_reason
        self.connection.execute(
            """
            UPDATE prospects
            SET verified_status = ?, fit_reason = ?,
                fit_confidence = COALESCE(?, fit_confidence),
                contact_name = ?, contact_role = ?, contact_channel = ?,
                channel_permission_status = ?, opt_out = ?, lead_status = ?,
                last_contact_at = COALESCE(?, last_contact_at),
                next_action = COALESCE(?, next_action),
                next_action_due = COALESCE(?, next_action_due),
                notes = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                merged_verified_status,
                merged_fit_reason,
                lead.fit_confidence,
                self._merge_unknown_text(existing["contact_name"], lead.contact_name),
                self._merge_unknown_text(existing["contact_role"], lead.contact_role),
                merged_channel,
                merged_permission,
                merged_opt_out,
                merged_status,
                lead.last_contact_at,
                lead.next_action,
                lead.next_action_due,
                merged_notes,
                now,
                existing["id"],
            ),
        )
        return int(existing["id"]), False

    @staticmethod
    def _merge_unknown_text(existing: str | None, incoming: str | None) -> str:
        old = canonical_text(existing) or "unknown"
        new = canonical_text(incoming) or "unknown"
        if is_unknown(new) and not is_unknown(old):
            return old
        return "unknown" if is_unknown(new) else new

    @staticmethod
    def _merge_contact_channel(existing: str | None, incoming: str | None) -> str:
        new = canonical_text(incoming) or "unknown"
        return "unknown" if is_unknown(new) else new

    @staticmethod
    def _merge_discovery_channel(existing: str | None, incoming: str | None) -> str:
        """Keep an existing known channel when discovery has no channel fact."""

        old = canonical_text(existing) or "unknown"
        new = canonical_text(incoming) or "unknown"
        if not is_unknown(old):
            return old
        return "unknown" if is_unknown(new) else new

    @staticmethod
    def _merge_permission(existing: str | None, incoming: str) -> str:
        old = normalize_token(existing)
        new = normalize_token(incoming)
        # An explicit block/withdrawal is never weakened by a later unknown.
        if old in {"blocked", "withdrawn"} and new == "unknown":
            return old
        return new or "unknown"

    @staticmethod
    def _merge_discovery_permission(existing: str | None, incoming: str) -> str:
        """Do not treat missing source contact data as a permission change."""

        old = normalize_token(existing)
        new = normalize_token(incoming)
        if old and old != "unknown":
            return old
        return new or "unknown"

    @staticmethod
    def _merge_verified_status(existing: str | None, incoming: str) -> str:
        """A discovery observation cannot downgrade a stronger existing status."""

        old = normalize_token(existing)
        new = normalize_token(incoming)
        if new == "discovered" and old not in {"", "unknown", "discovered"}:
            return canonical_text(existing) or incoming
        return incoming

    @staticmethod
    def _merge_lead_status(existing: str, incoming: str | None) -> str:
        if not incoming:
            return existing
        if incoming == "new" and existing not in {"new", "unknown"}:
            return existing
        return incoming

    @staticmethod
    def _merge_notes(existing: str | None, incoming: str) -> str:
        old = canonical_text(existing)
        new = canonical_text(incoming)
        if not new or new == old:
            return old
        return f"{old}\n{new}" if old else new

    def _refresh_score(self, company_id: int) -> None:
        row = self.connection.execute(
            """
            SELECT c.region, c.industry, c.website, p.*,
                   (SELECT COUNT(*) FROM source_evidence s WHERE s.prospect_id = p.id)
                       AS source_evidence_count
            FROM companies c JOIN prospects p ON p.company_id = c.id
            WHERE c.id = ?
            """,
            (company_id,),
        ).fetchone()
        if row is None:
            return
        score = calculate_fit_score(
            region=row["region"],
            industry=row["industry"],
            verified_status=row["verified_status"],
            fit_reason=row["fit_reason"],
            source_evidence_count=row["source_evidence_count"],
            website_present=bool(row["website"]),
            confidence=row["fit_confidence"],
        )
        self.connection.execute(
            "UPDATE prospects SET fit_score = ?, score_reasons_json = ? WHERE id = ?",
            (score.score, json.dumps(list(score.reasons), ensure_ascii=False), row["id"]),
        )

    def find_company(self, lead: ParsedLead) -> sqlite3.Row | None:
        return self._find_company(lead)

    def upsert_company(self, lead: ParsedLead) -> tuple[int, bool]:
        return self._upsert_company(lead)

    def list_companies(
        self, *, include_inactive: bool = False, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if company_id is not None:
            # Tenant-scoped callers only ever see their own company record.
            clauses.append("id = ?")
            params.append(company_id)
        elif not include_inactive:
            clauses.append("(normalized_domain IS NOT NULL OR name IS NOT NULL)")
        where = _where_clause(clauses)
        rows = self.connection.execute(
            f"SELECT * FROM companies{where} ORDER BY id", params
        ).fetchall()
        return [_row_dict(row) for row in rows]

    def get_company(self, company_id: int) -> dict[str, Any]:
        row = self.connection.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"company {company_id} was not found")
        return _row_dict(row)

    def create_company(
        self,
        *,
        name: str,
        region: str,
        industry: str,
        website: str | None = None,
        normalized_domain: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        cursor = self.connection.execute(
            """
            INSERT INTO companies
                (name, normalized_name, website, normalized_domain, region, normalized_region, industry, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                normalize_name(name),
                website,
                normalized_domain,
                region,
                normalize_region(region),
                industry,
                now,
                now,
            ),
        )
        company_id = int(cursor.lastrowid)
        self._record_audit(
            actor="system",
            action="company_created",
            object_type="company",
            object_id=company_id,
            metadata={"company_id": company_id},
        )
        return self.get_company(company_id)

    def update_company(
        self,
        company_id: int,
        *,
        name: str | None = None,
        region: str | None = None,
        industry: str | None = None,
        website: str | None = None,
        normalized_domain: str | None = None,
    ) -> dict[str, Any]:
        sets = []
        args: list[Any] = []
        if name is not None:
            sets += ["name = ?", "normalized_name = ?"]
            args += [name, normalize_name(name)]
        if region is not None:
            sets += ["region = ?", "normalized_region = ?"]
            args += [region, normalize_region(region)]
        if industry is not None:
            sets.append("industry = ?")
            args.append(industry)
        if website is not None:
            sets.append("website = ?")
            args.append(website)
        if normalized_domain is not None:
            sets.append("normalized_domain = ?")
            args.append(normalized_domain)
        if sets:
            sets.append("updated_at = ?")
            args.append(utc_now())
            args.append(company_id)
            self.connection.execute(
                f"UPDATE companies SET {', '.join(sets)} WHERE id = ?", args
            )
        self._record_audit(
            actor="system",
            action="company_updated",
            object_type="company",
            object_id=company_id,
            metadata={"company_id": company_id},
        )
        return self.get_company(company_id)

    def delete_company(self, company_id: int) -> None:
        # Hard deletion is reserved for Phase 2 (tenant archive). Fail closed now.
        raise NotImplementedError("delete_company is not implemented; use Phase 2")

    def create_prospect(self, lead: ParsedLead, company_id: int) -> dict[str, Any]:
        evidence_count = 0
        score = calculate_fit_score(
            region=lead.region,
            industry=lead.industry,
            verified_status=lead.verified_status,
            fit_reason=lead.fit_reason,
            source_evidence_count=evidence_count,
            confidence=lead.fit_confidence,
        )
        cursor = self.connection.execute(
            """
            INSERT INTO prospects
                (company_id, verified_status, fit_reason, fit_confidence, fit_score, score_reasons_json,
                 contact_name, contact_role, contact_channel, contact_email, contact_phone,
                 channel_permission_status, opt_out,
                 lead_status, last_contact_at, next_action, next_action_due, notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                company_id,
                lead.verified_status,
                lead.fit_reason,
                lead.fit_confidence,
                score.score,
                json.dumps(list(score.reasons), ensure_ascii=False),
                lead.contact_name,
                lead.contact_role,
                lead.contact_channel,
                lead.contact_email,
                lead.contact_phone,
                lead.channel_permission_status,
                lead.opt_out,
                lead.lead_status or "new",
                lead.last_contact_at,
                lead.next_action,
                lead.next_action_due,
                lead.notes,
                utc_now(),
                utc_now(),
            ),
        )
        prospect_id = int(cursor.lastrowid)
        self._record_audit(
            actor="system",
            action="prospect_created",
            object_type="prospect",
            object_id=prospect_id,
            metadata={"prospect_id": prospect_id},
        )
        return self.get_prospect(prospect_id)

    def update_prospect(self, prospect_id: int, updates: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {
            "verified_status", "fit_reason", "fit_confidence", "contact_name",
            "contact_role", "contact_channel", "contact_email", "contact_phone",
            "channel_permission_status", "opt_out",
            "lead_status", "last_contact_at", "next_action", "next_action_due", "notes",
        }
        sets, values = [], []
        for field, value in updates.items():
            if field not in allowed:
                raise ValidationError(f"update_prospect does not support field {field!r}")
            sets.append(f"{field} = ?")
            if field == "opt_out":
                values.append(1 if value else 0)
            elif field == "fit_confidence":
                values.append(float(value) if value is not None else None)
            else:
                values.append(value)
        if sets:
            sets.append("updated_at = ?")
            values.extend([utc_now(), prospect_id])
            self.connection.execute(
                f"UPDATE prospects SET {', '.join(sets)} WHERE id = ?", values
            )
        self._record_audit(
            actor="system",
            action="prospect_updated",
            object_type="prospect",
            object_id=prospect_id,
            metadata={"prospect_id": prospect_id},
        )
        return self.get_prospect(prospect_id)

    def update_lead_status(self, prospect_id: int, lead_status: str) -> dict[str, Any]:
        if lead_status not in LEAD_STATUSES:
            raise ValidationError(f"unsupported lead_status {lead_status!r}")
        now = utc_now()
        self.connection.execute(
            "UPDATE prospects SET lead_status = ?, updated_at = ? WHERE id = ?",
            (lead_status, now, prospect_id),
        )
        self._record_audit(
            actor="system",
            action="lead_status_updated",
            object_type="prospect",
            object_id=prospect_id,
            metadata={"prospect_id": prospect_id, "lead_status": lead_status},
        )
        return self.get_prospect(prospect_id)

    def add_source_evidence(
        self, prospect_id: int, *, source_url: str, observed_at: str, researcher: str,
        verified_status: str, fit_reason: str, notes: str,
    ) -> list[dict[str, Any]]:
        if self.get_prospect(prospect_id) is None:
            raise NotFoundError(f"prospect {prospect_id} was not found")
        now = utc_now()
        self.connection.execute(
            """
            INSERT INTO source_evidence
                (prospect_id, source_url, observed_at, researcher, verified_status, fit_reason, notes, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (prospect_id, source_url, observed_at, researcher, verified_status, fit_reason, notes, now),
        )
        self._refresh_score(prospect_id)
        return self.list_source_evidence(prospect_id)

    def get_prospect(
        self, prospect_id: int, *, company_id: int | None = None
    ) -> dict[str, Any]:
        sql = """
            SELECT p.*, c.name AS company_name, c.website, c.normalized_domain,
                   c.region, c.industry,
                   (SELECT COUNT(*) FROM source_evidence s WHERE s.prospect_id = p.id)
                       AS source_evidence_count
            FROM prospects p JOIN companies c ON c.id = p.company_id
            WHERE p.id = ?
        """
        params: list[Any] = [prospect_id]
        if company_id is not None:
            sql += " AND p.company_id = ?"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"prospect {prospect_id} was not found")
        result = _row_dict(row)
        result["score_reasons"] = json.loads(result.pop("score_reasons_json"))
        result["fit_confidence"] = (
            float(result["fit_confidence"]) if result["fit_confidence"] is not None else None
        )
        result["opt_out"] = None if result["opt_out"] is None else bool(result["opt_out"])
        result["score_disclaimer"] = SCORING_DISCLAIMER
        return result

    def list_prospects(
        self, *, lead_status: str | None = None, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if lead_status:
            clauses.append("lead_status = ?")
            params.append(normalize_token(lead_status))
        if company_id is not None:
            clauses.append("company_id = ?")
            params.append(company_id)
        where = _where_clause(clauses)
        rows = self.connection.execute(
            f"SELECT id FROM prospects{where} ORDER BY id", params
        ).fetchall()
        return [self.get_prospect(int(row["id"])) for row in rows]

    def list_source_evidence(self, prospect_id: int) -> list[dict[str, Any]]:
        # This lookup also checks that the prospect exists and keeps the public
        # method's failure mode consistent with get_prospect.
        self.get_prospect(prospect_id)
        rows = self.connection.execute(
            """
            SELECT id, prospect_id, source_url, observed_at, researcher,
                   verified_status, fit_reason, notes, recorded_at
            FROM source_evidence
            WHERE prospect_id = ?
            ORDER BY observed_at, id
            """,
            (prospect_id,),
        ).fetchall()
        return [_row_dict(row) for row in rows]

    def record_requirements_meeting(
        self,
        prospect_id: int,
        *,
        meeting_at: str,
        notes: str,
        notes_permission: str,
        recording_policy: str,
        actor: str,
    ) -> dict[str, Any]:
        """Record human-authored notes from a completed customer meeting.

        This local milestone stores meeting metadata only.  It never records
        audio, invokes a calendar/provider, or treats notes as approved scope.
        Early lead states advance to ``discovery_complete``; later states are
        preserved so a meeting cannot downgrade proposal or delivery work.
        """

        human_actor = _validate_human_actor(actor, field_name="actor")
        try:
            normalized_meeting_at = parse_utc_timestamp(meeting_at, field_name="meeting_at")
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValidationError(str(exc)) from exc
        meeting_notes = canonical_text(notes)
        if not meeting_notes:
            raise ValidationError("meeting notes are required")
        notes_permission_value = normalize_token(notes_permission)
        if notes_permission_value not in MEETING_NOTES_PERMISSIONS:
            raise ValidationError(
                "notes_permission must be one of: "
                + ", ".join(sorted(MEETING_NOTES_PERMISSIONS))
            )
        policy = normalize_token(recording_policy)
        if policy not in MEETING_RECORDING_POLICIES:
            raise ValidationError(
                "recording_policy must be one of: "
                + ", ".join(sorted(MEETING_RECORDING_POLICIES))
            )

        self.get_prospect(prospect_id)
        created_at = utc_now()
        with self._transaction():
            cursor = self.connection.execute(
                """
                INSERT INTO requirements_meetings
                    (prospect_id, meeting_at, notes, notes_permission, recording_policy, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prospect_id,
                    normalized_meeting_at,
                    meeting_notes,
                    notes_permission_value,
                    policy,
                    human_actor,
                    created_at,
                ),
            )
            meeting_id = int(cursor.lastrowid)

            current = self.connection.execute(
                "SELECT lead_status FROM prospects WHERE id = ?", (prospect_id,)
            ).fetchone()
            if current is None:  # pragma: no cover - get_prospect checked this before the transaction.
                raise NotFoundError(f"prospect {prospect_id} was not found")
            current_status = normalize_token(current["lead_status"])
            next_status = self._lead_status_after_meeting(current_status)
            if next_status != current_status:
                self.connection.execute(
                    "UPDATE prospects SET lead_status = ?, updated_at = ? WHERE id = ?",
                    (next_status, created_at, prospect_id),
                )

            self._record_audit(
                actor=human_actor,
                action="meeting_recorded",
                object_type="meeting",
                object_id=meeting_id,
                metadata={
                    "meeting_id": meeting_id,
                    "prospect_id": prospect_id,
                    "meeting_at": normalized_meeting_at,
                    "notes_permission": notes_permission_value,
                    "recording_policy": policy,
                    "lead_status_before": current_status,
                    "lead_status_after": next_status,
                    "notes_recorded": True,
                },
            )
        return self.get_requirements_meeting(meeting_id)

    @staticmethod
    def _lead_status_after_meeting(current_status: str | None) -> str:
        normalized = normalize_token(current_status)
        if normalized in _MEETING_ADVANCEABLE_LEAD_STATUSES:
            return "discovery_complete"
        return normalized or "discovery_complete"

    def get_requirements_meeting(self, meeting_id: int) -> dict[str, Any]:
        row = self.connection.execute(
            """
            SELECT m.*, p.lead_status, c.name AS company_name
            FROM requirements_meetings m
            JOIN prospects p ON p.id = m.prospect_id
            JOIN companies c ON c.id = p.company_id
            WHERE m.id = ?
            """,
            (meeting_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"meeting {meeting_id} was not found")
        return _row_dict(row)

    def list_requirements_meetings(self, *, prospect_id: int | None = None) -> list[dict[str, Any]]:
        if prospect_id is not None:
            self.get_prospect(prospect_id)
            rows = self.connection.execute(
                "SELECT id FROM requirements_meetings WHERE prospect_id = ? ORDER BY meeting_at, id",
                (prospect_id,),
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT id FROM requirements_meetings ORDER BY meeting_at, id"
            ).fetchall()
        return [self.get_requirements_meeting(int(row["id"])) for row in rows]

    def capture_requirements(
        self,
        meeting_id: int,
        document: Mapping[str, object],
        *,
        actor: str,
        status: str | None = None,
        supersedes_document_id: int | None = None,
    ) -> dict[str, Any]:
        """Capture a versioned requirements draft tied to a completed meeting."""

        human_actor = _validate_human_actor(actor, field_name="actor")
        if not isinstance(document, Mapping):
            raise ValidationError("requirements document must be an object")
        if supersedes_document_id is not None and (
            isinstance(supersedes_document_id, bool) or not isinstance(supersedes_document_id, int)
        ):
            raise ValidationError("supersedes_document_id must be an integer")
        for field in ("document_version", "meeting_id", "prospect_id"):
            if field in document and (isinstance(document[field], bool) or not isinstance(document[field], int)):
                raise ValidationError(f"{field} must be an integer")
        meeting = self.get_requirements_meeting(meeting_id)
        prospect = self.get_prospect(int(meeting["prospect_id"]))
        requested_status = status if status is not None else document.get("status", "DRAFT")
        if not isinstance(requested_status, str):
            raise ValidationError("requirements status must be a string")
        requested_status = canonical_text(requested_status)
        if "status" in document and document["status"] != requested_status:
            raise ValidationError("document status and requested status do not match")
        if "approval" in document and document["approval"] is not None:
            raise ValidationError("requirements capture cannot include approval metadata")
        if "meeting_id" in document and document["meeting_id"] != meeting_id:
            raise ValidationError("document meeting_id does not match the completed meeting")
        if "prospect_id" in document and document["prospect_id"] != int(meeting["prospect_id"]):
            raise ValidationError("document prospect_id does not match the completed meeting's prospect")

        client = document.get("client")
        if isinstance(client, dict) and isinstance(client.get("business_name"), str):
            if normalize_name(client["business_name"]) != normalize_name(prospect["company_name"]):
                raise ValidationError("client.business_name must match the linked prospect")

        supplied_version = document.get("document_version")
        with self._transaction():
            latest = self.connection.execute(
                "SELECT COALESCE(MAX(document_version), 0) AS version "
                "FROM requirements_documents WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            next_version = int(latest["version"]) + 1
            if supplied_version is not None and supplied_version != next_version:
                raise ValidationError(f"document_version must be the next version ({next_version})")

            approved = self.connection.execute(
                "SELECT id, document_version FROM requirements_documents WHERE meeting_id = ? "
                "AND status = 'APPROVED' ORDER BY document_version DESC LIMIT 1",
                (meeting_id,),
            ).fetchone()
            if approved is not None and supersedes_document_id is None:
                raise ValidationError("an approved baseline requires an explicit superseding version")
            if supersedes_document_id is not None:
                if approved is None or int(approved["id"]) != supersedes_document_id:
                    raise ValidationError("supersedes_document_id must identify the current approved baseline")

            prepared = dict(document)
            prepared["meeting_id"] = meeting_id
            prepared["prospect_id"] = int(meeting["prospect_id"])
            prepared["document_version"] = next_version
            prepared["status"] = requested_status
            prepared["approval"] = None
            validated = requirements_contract.validate_document(
                prepared,
                expected_meeting_id=meeting_id,
                expected_prospect_id=int(meeting["prospect_id"]),
                require_ready_content=requested_status == "READY_FOR_REVIEW",
                allow_approved=False,
            )
            digest = requirements_contract.content_hash(validated)
            created_at = utc_now()
            cursor = self.connection.execute(
                """
                INSERT INTO requirements_documents
                    (prospect_id, meeting_id, document_version, status, content_json,
                     content_hash, created_by, created_at, supersedes_document_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(meeting["prospect_id"]),
                    meeting_id,
                    next_version,
                    requested_status,
                    requirements_contract.canonical_json(validated),
                    digest,
                    human_actor,
                    created_at,
                    supersedes_document_id,
                ),
            )
            document_id = int(cursor.lastrowid)
            self._record_audit(
                actor=human_actor,
                action="requirements_created",
                object_type="requirements_document",
                object_id=document_id,
                metadata={
                    "document_id": document_id,
                    "meeting_id": meeting_id,
                    "prospect_id": int(meeting["prospect_id"]),
                    "document_version": next_version,
                    "status": requested_status,
                    "content_hash": digest,
                    "supersedes_document_id": supersedes_document_id,
                },
            )
            if supersedes_document_id is not None:
                self._record_audit(
                    actor=human_actor,
                    action="requirements_superseding_created",
                    object_type="requirements_document",
                    object_id=document_id,
                    metadata={
                        "document_id": document_id,
                        "supersedes_document_id": supersedes_document_id,
                        "document_version": next_version,
                    },
                )
        return self.get_requirements_document(document_id)

    def get_requirements_document(self, document_id: int) -> dict[str, Any]:
        row = self.connection.execute(
            """
            SELECT r.*, m.meeting_at, c.name AS company_name
            FROM requirements_documents r
            JOIN requirements_meetings m ON m.id = r.meeting_id
            JOIN prospects p ON p.id = r.prospect_id
            JOIN companies c ON c.id = p.company_id
            WHERE r.id = ?
            """,
            (document_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"requirements document {document_id} was not found")
        result = _row_dict(row)
        try:
            result["document"] = json.loads(result.pop("content_json"))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValidationError(f"requirements document {document_id} contains invalid JSON") from exc
        self._validate_requirements_record_integrity(result)
        return result

    @staticmethod
    def _validate_requirements_record_integrity(
        record: Mapping[str, Any], *, require_ready_content: bool = False, allow_approved: bool = True
    ) -> dict[str, object]:
        """Validate stored linkage, lifecycle metadata, and both content hashes."""

        document = requirements_contract.validate_document(
            record["document"],
            expected_meeting_id=int(record["meeting_id"]),
            expected_prospect_id=int(record["prospect_id"]),
            require_ready_content=require_ready_content,
            allow_approved=allow_approved,
        )
        if document.get("status") != record["status"]:
            raise ValidationError("requirements document lifecycle status does not match its stored record")
        if document["document_version"] != record["document_version"]:
            raise ValidationError("requirements document version does not match its stored record")

        digest = requirements_contract.content_hash(document)
        if digest != record["content_hash"]:
            raise ValidationError("requirements document content hash does not match its stored version")

        approval = document.get("approval")
        approved_columns = (record["approved_by"], record["approved_at"], record["approved_hash"])
        if record["status"] in {"APPROVED", "SUPERSEDED"}:
            if not isinstance(approval, dict):  # pragma: no cover - validate_document checks this first.
                raise ValidationError("approved requirements must contain approval metadata")
            if approval.get("scope_version_hash") != digest:
                raise ValidationError("requirements approval hash does not match its stored version")
            if approval.get("approved_by") != record["approved_by"]:
                raise ValidationError("requirements approval actor does not match its stored record")
            if approval.get("approved_at") != record["approved_at"]:
                raise ValidationError("requirements approval timestamp does not match its stored record")
            if record["approved_hash"] != digest:
                raise ValidationError("requirements approved hash does not match its stored version")
        elif approval is not None or any(value is not None for value in approved_columns):
            raise ValidationError("unapproved requirements contain approval metadata")
        return document

    def list_requirements_documents(
        self,
        *,
        prospect_id: int | None = None,
        meeting_id: int | None = None,
    ) -> list[dict[str, Any]]:
        if prospect_id is not None:
            self.get_prospect(prospect_id)
        if meeting_id is not None:
            meeting = self.get_requirements_meeting(meeting_id)
            if prospect_id is not None and int(meeting["prospect_id"]) != prospect_id:
                raise ValidationError("meeting_id does not belong to prospect_id")
        clauses: list[str] = []
        values: list[int] = []
        if prospect_id is not None:
            clauses.append("prospect_id = ?")
            values.append(prospect_id)
        if meeting_id is not None:
            clauses.append("meeting_id = ?")
            values.append(meeting_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self.connection.execute(
            f"SELECT id FROM requirements_documents{where} ORDER BY meeting_id, document_version, id",
            tuple(values),
        ).fetchall()
        return [self.get_requirements_document(int(row["id"])) for row in rows]

    def export_requirements(
        self,
        document_id: int,
        destination: str | os.PathLike[str] | TextIO,
        *,
        actor: str,
    ) -> dict[str, object]:
        """Commit an attributed export audit before delivering the document."""

        if not isinstance(actor, str):
            raise ValidationError("actor must be a non-empty human actor")
        human_actor = _validate_human_actor(actor, field_name="actor")
        try:
            human_actor.encode("utf-8")
        except UnicodeError as exc:
            raise ValidationError("actor must contain valid UTF-8 text") from exc
        record = self.get_requirements_document(document_id)
        document = self._validate_requirements_record_integrity(record)
        digest = requirements_contract.content_hash(document)
        try:
            text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
            payload = text.encode("utf-8")
        except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
            raise ValidationError(f"requirements export could not be serialized: {exc}") from exc
        if hasattr(destination, "write"):
            handle = destination  # type: ignore[assignment]
            destination_label = "-"
            destination_type = "stream"
        else:
            path = Path(destination)  # type: ignore[arg-type]
            destination_label = str(path)
            destination_type = "file"
            sqlite_filename = next(
                row["file"] for row in self.connection.execute("PRAGMA database_list") if row["name"] == "main"
            )
            try:
                destination_resolved = path.resolve()
                if sqlite_filename:
                    sqlite_path = Path(sqlite_filename)
                    # SQLite can retain a symlink spelling for its companion files.
                    protected_paths = {
                        Path(f"{filename}{suffix}").resolve()
                        for filename in (sqlite_path, sqlite_path.resolve())
                        for suffix in ("", "-wal", "-shm", "-journal")
                    }
                    if destination_resolved in protected_paths:
                        raise ValidationError(
                            "requirements export destination must not overwrite the active SQLite database or its companion files"
                        )
                if path.is_symlink():
                    path.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ValidationError(f"requirements export destination could not be resolved: {exc}") from exc
        staged_path: Path | None = None
        audit_committed = False
        try:
            if destination_type == "file":
                path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=path.parent, prefix=".requirements-", suffix=".tmp", delete=False
                ) as staged:
                    staged_path = Path(staged.name)
                    if staged.write(payload) != len(payload):
                        raise OSError("short write while staging requirements export")
                    staged.flush()
                    os.fsync(staged.fileno())
            with self._transaction():
                self._record_audit(
                    actor=human_actor,
                    action="requirements_exported",
                    object_type="requirements_document",
                    object_id=document_id,
                    metadata={
                        "document_id": document_id,
                        "document_version": record["document_version"],
                        "status": record["status"],
                        "content_hash": digest,
                        "created_by": record["created_by"],
                        "destination": destination_label,
                        "destination_type": destination_type,
                        "delivery_confirmed": False,
                        "delivery_order": "audit_before_delivery",
                    },
                )
            audit_committed = True
            try:
                if destination_type == "stream":
                    if handle.write(text) != len(text):
                        raise OSError("short write while delivering requirements export")
                    handle.flush()
                else:
                    os.replace(staged_path, path)
                    staged_path = None
            except Exception as exc:
                raise OSError(f"requirements export audit committed but delivery failed/unconfirmed: {exc}") from exc
        finally:
            if staged_path is not None:
                try:
                    staged_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    state = "audit committed but delivery failed/unconfirmed; " if audit_committed else ""
                    raise OSError(
                        f"requirements export {state}cleanup failed; owned staged file may remain at "
                        f"{staged_path}; manual cleanup may be required: {exc}"
                    ) from exc
        return document

    def approve_requirements(
        self,
        document_id: int,
        *,
        actor: str,
        approved_at: str | None = None,
    ) -> dict[str, Any]:
        """Explicitly approve a READY_FOR_REVIEW baseline without mutation."""

        try:
            human_actor = _validate_human_actor(actor, field_name="approver")
        except ValidationError as exc:
            raise ApprovalError(str(exc)) from exc

        with self._transaction():
            try:
                record = self.get_requirements_document(document_id)
                if record["status"] != "READY_FOR_REVIEW":
                    raise ApprovalError("only READY_FOR_REVIEW requirements can be approved")
                document = self._validate_requirements_record_integrity(
                    record, require_ready_content=True, allow_approved=False
                )
                digest = requirements_contract.content_hash(document)
                timestamp = (
                    requirements_contract.normalize_approval_timestamp(approved_at)
                    if approved_at is not None
                    else utc_now()
                )
                approved_document = requirements_contract.approve_document(
                    document,
                    actor=human_actor,
                    approved_at=timestamp,
                    scope_hash=digest,
                )
            except ValidationError as exc:
                raise ApprovalError(str(exc)) from exc

            approved = self.connection.execute(
                "SELECT id FROM requirements_documents WHERE meeting_id = ? AND status = 'APPROVED' "
                "ORDER BY document_version DESC LIMIT 1",
                (record["meeting_id"],),
            ).fetchone()
            supersedes_id = record["supersedes_document_id"]
            if approved is not None and supersedes_id is None:
                raise ApprovalError("an approved baseline requires an explicit superseding version")
            if supersedes_id is not None:
                if approved is None or approved["id"] != supersedes_id:
                    raise ApprovalError("supersedes_document_id must identify the current approved baseline")
                try:
                    previous = self.get_requirements_document(int(supersedes_id))
                except ValidationError as exc:
                    raise ApprovalError(str(exc)) from exc
                if (
                    previous["meeting_id"] != record["meeting_id"]
                    or previous["prospect_id"] != record["prospect_id"]
                    or previous["document_version"] >= record["document_version"]
                ):
                    raise ApprovalError("superseded requirements must belong to the same meeting and prospect and be older")

            updated = self.connection.execute(
                """
                UPDATE requirements_documents
                SET status = 'APPROVED', content_json = ?, approved_by = ?,
                    approved_at = ?, approved_hash = ?
                WHERE id = ? AND status = 'READY_FOR_REVIEW' AND content_hash = ?
                """,
                (
                    requirements_contract.canonical_json(approved_document),
                    human_actor,
                    timestamp,
                    digest,
                    document_id,
                    digest,
                ),
            )
            if updated.rowcount != 1:
                raise ApprovalError("requirements document changed or was already approved; reload and retry")
            if supersedes_id is not None:
                previous_document = dict(previous["document"])
                previous_document["status"] = "SUPERSEDED"
                previous_document = requirements_contract.validate_document(
                    previous_document,
                    expected_meeting_id=int(previous["meeting_id"]),
                    expected_prospect_id=int(previous["prospect_id"]),
                    allow_approved=True,
                )
                self.connection.execute(
                    "UPDATE requirements_documents SET status = 'SUPERSEDED', content_json = ? WHERE id = ?",
                    (requirements_contract.canonical_json(previous_document), int(supersedes_id)),
                )
                self._record_audit(
                    actor=human_actor,
                    action="requirements_superseded",
                    object_type="requirements_document",
                    object_id=int(supersedes_id),
                    metadata={
                        "superseded_document_id": int(supersedes_id),
                        "superseding_document_id": document_id,
                        "superseding_version": record["document_version"],
                    },
                )
            self._record_audit(
                actor=human_actor,
                action="requirements_approved",
                object_type="requirements_document",
                object_id=document_id,
                metadata={
                    "document_id": document_id,
                    "document_version": record["document_version"],
                    "approved_by": human_actor,
                    "approved_at": timestamp,
                    "scope_version_hash": digest,
                },
            )
        return self.get_requirements_document(document_id)

    def _seed_default_service_packages(self) -> None:
        count = self.connection.execute("SELECT COUNT(*) AS count FROM service_packages").fetchone()["count"]
        if count:
            return
        now = utc_now()
        self.connection.executemany(
            """
            INSERT INTO service_packages
                (name, description, price_amount, currency, active, delivery_notes, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?)
            """,
            [
                (
                    item["name"],
                    item["description"],
                    item["price_amount"],
                    item["currency"],
                    item["delivery_notes"],
                    now,
                    now,
                )
                for item in DEFAULT_SERVICE_PACKAGES
            ],
        )

    def record_audit(
        self,
        *,
        actor: str,
        action: str,
        object_type: str,
        object_id: int | None,
        metadata: Mapping[str, Any],
    ) -> None:
        """Public entry point for audit rows written by the API layer."""
        self._record_audit(
            actor=actor,
            action=action,
            object_type=object_type,
            object_id=object_id,
            metadata=metadata,
        )

    def _record_audit(
        self,
        *,
        actor: str,
        action: str,
        object_type: str,
        object_id: int | None,
        metadata: Mapping[str, Any],
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO audit_events
                (actor, action, object_type, object_id, occurred_at, metadata_json, send_performed)
            VALUES (?, ?, ?, ?, ?, ?, 0)
            """,
            (actor, action, object_type, object_id, utc_now(), json.dumps(dict(metadata), sort_keys=True)),
        )

    def create_service_package(
        self,
        *,
        name: str,
        description: str,
        price_amount: int | str,
        currency: str = "INR",
        active: bool | str | int = True,
        delivery_notes: str = "",
        actor: str,
    ) -> dict[str, Any]:
        package_name = canonical_text(name)
        if not package_name:
            raise ValidationError("package name is required")
        package_description = canonical_text(description)
        if not package_description:
            raise ValidationError("package description is required")
        amount = _validate_money_amount(price_amount)
        package_currency = _validate_currency(currency)
        active_flag = _parse_active(active)
        human_actor = _validate_human_actor(actor, field_name="actor")
        now = utc_now()
        with self._transaction():
            try:
                cursor = self.connection.execute(
                    """
                    INSERT INTO service_packages
                        (name, description, price_amount, currency, active, delivery_notes, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        package_name,
                        package_description,
                        amount,
                        package_currency,
                        active_flag,
                        canonical_text(delivery_notes),
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValidationError(f"service package {package_name!r} already exists") from exc
            package_id = int(cursor.lastrowid)
            self._record_audit(
                actor=human_actor,
                action="service_package_created",
                object_type="service_package",
                object_id=package_id,
                metadata={"package_id": package_id, "active": bool(active_flag)},
            )
        return self.get_service_package(package_id)

    def update_service_package(
        self,
        package_id: int,
        *,
        actor: str,
        name: str | None = None,
        description: str | None = None,
        price_amount: int | str | None = None,
        currency: str | None = None,
        active: bool | str | int | None = None,
        delivery_notes: str | None = None,
    ) -> dict[str, Any]:
        human_actor = _validate_human_actor(actor, field_name="actor")
        current = self.get_service_package(package_id)
        values = {
            "name": current["name"] if name is None else canonical_text(name),
            "description": current["description"] if description is None else canonical_text(description),
            "price_amount": current["price_amount"] if price_amount is None else _validate_money_amount(price_amount),
            "currency": current["currency"] if currency is None else _validate_currency(currency),
            "active": int(current["active"]) if active is None else _parse_active(active),
            "delivery_notes": current["delivery_notes"] if delivery_notes is None else canonical_text(delivery_notes),
        }
        if not values["name"]:
            raise ValidationError("package name is required")
        if not values["description"]:
            raise ValidationError("package description is required")
        now = utc_now()
        with self._transaction():
            try:
                self.connection.execute(
                    """
                    UPDATE service_packages
                    SET name = ?, description = ?, price_amount = ?, currency = ?,
                        active = ?, delivery_notes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        values["name"],
                        values["description"],
                        values["price_amount"],
                        values["currency"],
                        values["active"],
                        values["delivery_notes"],
                        now,
                        package_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValidationError(f"service package {values['name']!r} already exists") from exc
            self._record_audit(
                actor=human_actor,
                action="service_package_updated",
                object_type="service_package",
                object_id=package_id,
                metadata={"package_id": package_id, "active": bool(values["active"])},
            )
        return self.get_service_package(package_id)

    def get_service_package(self, package_id: int) -> dict[str, Any]:
        row = self.connection.execute("SELECT * FROM service_packages WHERE id = ?", (package_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"service package {package_id} was not found")
        result = _row_dict(row)
        result["active"] = bool(result["active"])
        return result

    def list_service_packages(self, *, include_inactive: bool = False) -> list[dict[str, Any]]:
        if include_inactive:
            rows = self.connection.execute("SELECT id FROM service_packages ORDER BY id").fetchall()
        else:
            rows = self.connection.execute("SELECT id FROM service_packages WHERE active = 1 ORDER BY id").fetchall()
        return [self.get_service_package(int(row["id"])) for row in rows]

    def create_order_request(
        self,
        prospect_id: int,
        package_id: int,
        *,
        requested_by: str,
        notes: str = "",
    ) -> dict[str, Any]:
        actor = _validate_human_actor(requested_by, field_name="requested_by")
        self.get_prospect(prospect_id)
        package = self.get_service_package(package_id)
        if not package["active"]:
            raise ValidationError(f"service package {package_id} is inactive")
        now = utc_now()
        with self._transaction():
            cursor = self.connection.execute(
                """
                INSERT INTO order_requests
                    (prospect_id, package_id, package_name, amount, currency, status,
                     requested_by, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'REQUESTED', ?, ?, ?, ?)
                """,
                (
                    prospect_id,
                    package_id,
                    package["name"],
                    package["price_amount"],
                    package["currency"],
                    actor,
                    canonical_text(notes),
                    now,
                    now,
                ),
            )
            order_id = int(cursor.lastrowid)
            self._record_audit(
                actor=actor,
                action="order_request_created",
                object_type="order_request",
                object_id=order_id,
                metadata={
                    "order_id": order_id,
                    "prospect_id": prospect_id,
                    "package_id": package_id,
                    "amount": package["price_amount"],
                    "currency": package["currency"],
                    "payment_verified": False,
                },
            )
        return self.get_order_request(order_id)

    def get_order_request(
        self, order_id: int, *, company_id: int | None = None
    ) -> dict[str, Any]:
        sql = """
            SELECT o.*, c.name AS company_name
            FROM order_requests o
            JOIN prospects p ON p.id = o.prospect_id
            JOIN companies c ON c.id = p.company_id
            WHERE o.id = ?
        """
        params: list[Any] = [order_id]
        if company_id is not None:
            sql += " AND p.company_id = ?"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"order request {order_id} was not found")
        return _row_dict(row)

    def list_order_requests(
        self, *, prospect_id: int | None = None, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if prospect_id is not None:
            self.get_prospect(prospect_id)
            clauses.append("prospect_id = ?")
            params.append(prospect_id)
        if company_id is not None:
            clauses.append(PROSPECT_COMPANY_PREDICATE)
            params.append(company_id)
        where = _where_clause(clauses)
        rows = self.connection.execute(
            f"SELECT id FROM order_requests{where} ORDER BY id", params
        ).fetchall()
        return [self.get_order_request(int(row["id"])) for row in rows]

    def create_payment_request(
        self,
        order_id: int,
        *,
        created_by: str,
        provider_reference: str | None = None,
        payment_link: str | None = None,
        upi_uri: str | None = None,
    ) -> dict[str, Any]:
        actor = _validate_human_actor(created_by, field_name="created_by")
        order = self.get_order_request(order_id)
        if order["status"] != "REQUESTED":
            raise ValidationError(f"order request {order_id} is not payable")
        with self._transaction():
            cursor = self.connection.execute(
                """
                INSERT INTO payment_requests
                    (order_id, amount, currency, status, provider_reference, payment_link,
                     upi_uri, provider_call_performed, created_by, created_at)
                VALUES (?, ?, ?, 'PENDING_PROVIDER', ?, ?, ?, 0, ?, ?)
                """,
                (
                    order_id,
                    order["amount"],
                    order["currency"],
                    canonical_text(provider_reference) or None,
                    canonical_text(payment_link) or None,
                    canonical_text(upi_uri) or None,
                    actor,
                    utc_now(),
                ),
            )
            payment_request_id = int(cursor.lastrowid)
            self._record_audit(
                actor=actor,
                action="payment_request_created",
                object_type="payment_request",
                object_id=payment_request_id,
                metadata={
                    "payment_request_id": payment_request_id,
                    "order_id": order_id,
                    "status": "PENDING_PROVIDER",
                    "provider_call_performed": False,
                    "payment_verified": False,
                },
            )
        return self.get_payment_request(payment_request_id)

    def get_payment_request(self, payment_request_id: int) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT * FROM payment_requests WHERE id = ?", (payment_request_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"payment request {payment_request_id} was not found")
        result = _row_dict(row)
        result["provider_call_performed"] = bool(result["provider_call_performed"])
        result["payment_verified"] = False
        return result

    def list_payment_requests(
        self, *, order_id: int | None = None, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if order_id is not None:
            self.get_order_request(order_id)
            clauses.append("order_id = ?")
            params.append(order_id)
        if company_id is not None:
            clauses.append(ORDER_COMPANY_PREDICATE)
            params.append(company_id)
        where = _where_clause(clauses)
        rows = self.connection.execute(
            f"SELECT id FROM payment_requests{where} ORDER BY id", params
        ).fetchall()
        return [self.get_payment_request(int(row["id"])) for row in rows]

    def create_outreach_draft(
        self,
        prospect_id: int,
        *,
        channel: str | None = None,
        content: str,
        created_by: str,
        subject: str = "",
        company_id: int | None = None,
    ) -> dict[str, Any]:
        """Create a draft that remains PENDING_APPROVAL and cannot send."""

        actor = canonical_text(created_by)
        if not actor:
            raise ValidationError("created_by is required")
        body = canonical_text(content)
        if not body:
            raise ValidationError("draft content is required")
        lead = self.get_prospect(prospect_id, company_id=company_id)
        draft_channel = normalize_token(channel) if channel is not None else normalize_token(lead["contact_channel"])
        if not draft_channel:
            draft_channel = "unknown"
        with self._transaction():
            cursor = self.connection.execute(
                """
                INSERT INTO outreach_drafts
                    (prospect_id, channel, subject, content, status, created_by,
                     created_at, send_performed)
                VALUES (?, ?, ?, ?, 'PENDING_APPROVAL', ?, ?, 0)
                """,
                (prospect_id, draft_channel, canonical_text(subject), body, actor, utc_now()),
            )
        return self.get_draft(int(cursor.lastrowid))

    def get_draft(self, draft_id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = """
            SELECT d.*, p.lead_status, p.opt_out, p.channel_permission_status,
                   p.contact_channel, p.contact_email, p.contact_phone,
                   p.company_id AS prospect_company_id, c.name AS company_name
            FROM outreach_drafts d
            JOIN prospects p ON p.id = d.prospect_id
            JOIN companies c ON c.id = p.company_id
            WHERE d.id = ?
        """
        params: list[Any] = [draft_id]
        if company_id is not None:
            sql += " AND p.company_id = ?"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"outreach draft {draft_id} was not found")
        result = _row_dict(row)
        result["send_performed"] = bool(result["send_performed"])
        result["opt_out"] = None if result["opt_out"] is None else bool(result["opt_out"])
        return result

    def list_drafts(self, *, company_id: int | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if company_id is not None:
            clauses.append(PROSPECT_COMPANY_PREDICATE)
            params.append(company_id)
        where = _where_clause(clauses)
        rows = self.connection.execute(
            f"SELECT id FROM outreach_drafts{where} ORDER BY id", params
        ).fetchall()
        return [self.get_draft(int(row["id"])) for row in rows]

    def approve_draft(
        self, draft_id: int, *, human_actor: str, company_id: int | None = None
    ) -> dict[str, Any]:
        """Approve a draft without sending it or invoking any provider.

        The human actor is an explicit local attestation; this milestone has no
        authentication system.  Known automation labels and blank actors are
        rejected so a caller cannot omit the human gate accidentally.
        """

        actor = canonical_text(human_actor)
        if not actor or normalize_token(actor) in _MACHINE_ACTOR_VALUES:
            raise ApprovalError("a non-empty human actor is required for approval")

        with self._transaction():
            row = self.connection.execute(
                """
                SELECT d.*, p.lead_status, p.opt_out, p.channel_permission_status,
                       p.contact_channel, p.id AS prospect_id
                FROM outreach_drafts d JOIN prospects p ON p.id = d.prospect_id
                WHERE d.id = ?
                """ + (" AND p.company_id = ?" if company_id is not None else ""),
                (draft_id,) if company_id is None else (draft_id, company_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"outreach draft {draft_id} was not found")
            if row["approved_at"] is not None:
                raise ApprovalError(f"outreach draft {draft_id} has already been approved")

            problems = self._approval_problems(row)
            if problems:
                raise ApprovalError("approval blocked: " + "; ".join(problems))

            approved_at = utc_now()
            self.connection.execute(
                "UPDATE prospects SET lead_status = 'approved_to_contact', updated_at = ? WHERE id = ?",
                (approved_at, row["prospect_id"]),
            )
            self.connection.execute(
                """
                UPDATE outreach_drafts
                SET approved_by = ?, approved_at = ?
                WHERE id = ?
                """,
                (actor, approved_at, draft_id),
            )
            metadata = {
                "draft_id": draft_id,
                "prospect_id": row["prospect_id"],
                "channel": row["channel"],
                "approval_status": "approved_to_contact",
                "send_performed": False,
                "provider_call_performed": False,
            }
            self.connection.execute(
                """
                INSERT INTO audit_events
                    (actor, action, object_type, object_id, occurred_at, metadata_json, send_performed)
                VALUES (?, 'outreach_draft_approved', 'outreach_draft', ?, ?, ?, 0)
                """,
                (actor, draft_id, approved_at, json.dumps(metadata, sort_keys=True)),
            )

        result = self.get_draft(draft_id)
        result["send_performed"] = False
        result["audit"] = metadata
        return result

    @staticmethod
    def _approval_problems(row: Mapping[str, Any]) -> list[str]:
        problems: list[str] = []
        opt_out = row["opt_out"]
        if opt_out == 1:
            problems.append("lead is opted out")
        elif opt_out is None:
            problems.append("opt-out status is unknown")

        permission = normalize_token(row["channel_permission_status"])
        if permission not in {"granted", "not_required_confirmed"}:
            problems.append(f"channel permission is {permission or 'unknown'}")

        contact_channel = normalize_token(row["contact_channel"])
        if contact_channel in {
            "",
            "unknown",
            "not_known",
            "not_provided",
            "not_available",
            "unavailable",
            "na",
            "n_a",
        }:
            problems.append("contact channel is unknown")
        elif normalize_token(row["channel"]) != contact_channel:
            problems.append("draft channel does not match the permitted contact channel")

        lead_status = normalize_token(row["lead_status"])
        if lead_status in {"blocked", "withdrawn", "suppressed", "opted_out", "unknown"}:
            problems.append(f"lead status is {lead_status}")
        return problems

    # -- Phase 3: outreach deliveries -------------------------------------- #

    def get_delivery(self, delivery_id: int) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT * FROM outreach_deliveries WHERE id = ?", (delivery_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"outreach delivery {delivery_id} was not found")
        return _row_dict(row)

    def list_deliveries(
        self,
        *,
        draft_id: int | None = None,
        company_id: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if draft_id is not None:
            clauses.append("draft_id = ?")
            params.append(draft_id)
        if company_id is not None:
            clauses.append("company_id = ?")
            params.append(company_id)
        query = f"SELECT * FROM outreach_deliveries{_where_clause(clauses)} ORDER BY id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        return [_row_dict(row) for row in self.connection.execute(query, params).fetchall()]

    def open_delivery(
        self,
        *,
        draft_id: int,
        company_id: int | None,
        prospect_id: int,
        channel: str,
        provider: str,
    ) -> tuple[dict[str, Any], bool]:
        """Start one send attempt for a draft, or return the existing one.

        Returns ``(delivery, created)``. A draft that is already queued, sent,
        delivered or dry-run has an existing delivery and is never enqueued a
        second time, so a retried job cannot double-send.
        """
        with self._transaction():
            existing = self.connection.execute(
                """SELECT * FROM outreach_deliveries
                   WHERE draft_id = ?
                     AND status IN ('queued', 'dry_run', 'sent', 'delivered')
                   ORDER BY id LIMIT 1""",
                (draft_id,),
            ).fetchone()
            if existing is not None:
                return _row_dict(existing), False
            cursor = self.connection.execute(
                """INSERT INTO outreach_deliveries
                       (company_id, draft_id, prospect_id, channel, provider,
                        provider_message_id, status, error, created_at, sent_at)
                   VALUES (?, ?, ?, ?, ?, '', 'queued', '', ?, NULL)""",
                (company_id, draft_id, prospect_id, channel, provider, utc_now()),
            )
        return self.get_delivery(int(cursor.lastrowid)), True

    def update_delivery(
        self,
        delivery_id: int,
        *,
        status: str | None = None,
        provider: str | None = None,
        provider_message_id: str | None = None,
        error: str | None = None,
        sent_at: str | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in DELIVERY_STATUSES:
            raise ValidationError(f"unsupported delivery status {status!r}")
        sets: list[str] = []
        values: list[Any] = []
        if status is not None:
            sets.append("status = ?")
            values.append(status)
        if provider is not None:
            sets.append("provider = ?")
            values.append(provider)
        if provider_message_id is not None:
            sets.append("provider_message_id = ?")
            values.append(provider_message_id)
        if error is not None:
            sets.append("error = ?")
            values.append(error)
        if sent_at is not None:
            sets.append("sent_at = ?")
            values.append(sent_at)
        if not sets:
            raise ValidationError("No updatable fields supplied")
        values.append(delivery_id)
        self.connection.execute(
            f"UPDATE outreach_deliveries SET {', '.join(sets)} WHERE id = ?", values
        )
        self.connection.commit()
        return self.get_delivery(delivery_id)

    # -- Phase 3: inbound webhook ledger ----------------------------------- #

    def record_webhook_event(
        self, *, event_id: str, kind: str, payload: Mapping[str, Any]
    ) -> bool:
        """Persist an inbound event; return False when it was already handled."""
        try:
            self.connection.execute(
                """INSERT INTO webhook_events (event_id, kind, payload_json, received_at)
                   VALUES (?, ?, ?, ?)""",
                (event_id, kind, json.dumps(dict(payload), sort_keys=True), utc_now()),
            )
        except sqlite3.IntegrityError:
            self.connection.rollback()
            return False
        self.connection.commit()
        return True

    def record_opt_out(
        self, prospect_id: int, *, actor: str, metadata: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Withdraw permission and suppress the lead in one transaction."""
        now = utc_now()
        with self._transaction():
            row = self.connection.execute(
                "SELECT id FROM prospects WHERE id = ?", (prospect_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"prospect {prospect_id} was not found")
            self.connection.execute(
                """UPDATE prospects
                   SET opt_out = 1, channel_permission_status = 'withdrawn',
                       lead_status = 'opted_out', updated_at = ?
                   WHERE id = ?""",
                (now, prospect_id),
            )
            self._record_audit(
                actor=actor,
                action="outreach_opt_out",
                object_type="prospect",
                object_id=prospect_id,
                metadata=dict(metadata),
            )
        return self.get_prospect(prospect_id)

    def list_audit_events(
        self,
        *,
        action: str | None = None,
        after: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM audit_events WHERE 1 = 1"
        params: list[Any] = []
        if action:
            query += " AND action = ?"
            params.append(action)
        if after is not None:
            query += " AND id > ?"
            params.append(after)
        query += " ORDER BY id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = self.connection.execute(query, params).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = _row_dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json"))
            item["send_performed"] = bool(item["send_performed"])
            result.append(item)
        return result

    def export_csv(self, destination: str | os.PathLike[str] | TextIO) -> int:
        """Export the current lead view using the template plus explainability columns.

        One row represents one deduplicated prospect.  The latest observed
        source is shown in template columns; ``source_evidence_count`` and
        ``source_researcher`` make it clear that other evidence remains in the
        database and can be read with ``list_source_evidence``.
        """

        rows = self.connection.execute(
            """
            SELECT p.*, c.name AS company_name, c.website, c.region, c.industry,
                   e.source_url, e.observed_at AS source_checked_at,
                   e.researcher AS source_researcher,
                   (SELECT COUNT(*) FROM source_evidence se WHERE se.prospect_id = p.id)
                       AS source_evidence_count
            FROM prospects p
            JOIN companies c ON c.id = p.company_id
            JOIN source_evidence e ON e.id = (
                SELECT se2.id FROM source_evidence se2
                WHERE se2.prospect_id = p.id
                ORDER BY se2.observed_at DESC, se2.id DESC LIMIT 1
            )
            ORDER BY p.id
            """
        ).fetchall()

        should_close = False
        if hasattr(destination, "write"):
            file_handle = destination  # type: ignore[assignment]
        else:
            path = Path(destination)  # type: ignore[arg-type]
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handle = path.open("w", encoding="utf-8", newline="")
            should_close = True
        try:
            writer = csv.DictWriter(file_handle, fieldnames=EXPORT_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                score_reasons = json.loads(row["score_reasons_json"])
                writer.writerow(
                    {
                        "company_name": row["company_name"],
                        "website": row["website"] or "",
                        "region": row["region"],
                        "industry": row["industry"],
                        "source_url": row["source_url"],
                        "source_checked_at": row["source_checked_at"],
                        "verified_status": row["verified_status"],
                        "contact_name": row["contact_name"],
                        "contact_role": row["contact_role"],
                        "contact_channel": row["contact_channel"],
                        "channel_permission_status": row["channel_permission_status"],
                        "fit_reason": row["fit_reason"],
                        "fit_confidence": "" if row["fit_confidence"] is None else row["fit_confidence"],
                        "lead_status": row["lead_status"],
                        "last_contact_at": row["last_contact_at"] or "",
                        "next_action": row["next_action"] or "",
                        "next_action_due": row["next_action_due"] or "",
                        "opt_out": "unknown" if row["opt_out"] is None else ("true" if row["opt_out"] else "false"),
                        "notes": row["notes"],
                        "source_researcher": row["source_researcher"],
                        "source_evidence_count": row["source_evidence_count"],
                        "fit_score": row["fit_score"],
                        "score_reasons": json.dumps(score_reasons, ensure_ascii=False),
                    }
                )
        finally:
            if should_close:
                file_handle.close()
        return len(rows)

    def create_client_requirement(self, prospect_id: int, body_json: str, document_version: int, status: str, created_by: str | None = None) -> dict[str, Any]:
        now = utc_now()
        self.connection.execute(
            "INSERT INTO client_requirements (prospect_id, document_version, status, body_json, created_by, created_at, updated_at, send_performed) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (prospect_id, document_version, status, body_json, created_by, now, now),
        )
        self.connection.commit()
        return self.get_client_requirement(int(self.connection.execute("SELECT last_insert_rowid()").fetchone()[0]))

    def get_client_requirement(self, id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM client_requirements WHERE id = ?"
        params: list[Any] = [id]
        if company_id is not None:
            sql += f" AND {PROSPECT_COMPANY_PREDICATE}"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"client requirements {id} was not found")
        return self._requirement_row(row)

    # ------------------------------------------------------------------ #
    # Meetings (customer meetings)                                       #
    # ------------------------------------------------------------------ #

    def create_meeting(self, prospect_id: int, company_id: int, title: str, scheduled_at: str, timezone: str = "UTC", agenda: str = "", notes: str = "", created_by: str | None = None) -> dict:
        now = utc_now()
        prospect = self.get_prospect(prospect_id)
        if prospect["company_id"] != company_id:
            raise ValidationError(f"Prospect {prospect_id} does not belong to this company", errors=["cross_tenant_prospect"])
        self.connection.execute(
            "INSERT INTO meetings (company_id, prospect_id, title, scheduled_at, timezone, status, agenda, notes, created_by, created_at, updated_at, send_performed) VALUES (?, ?, ?, ?, ?, 'SCHEDULED', ?, ?, ?, ?, ?, 0)",
            (company_id, prospect_id, title, scheduled_at, timezone, agenda, notes, created_by, now, now),
        )
        self.connection.commit()
        return self.get_meeting(int(self.connection.execute("SELECT last_insert_rowid()").fetchone()[0]))

    def get_meeting(self, meeting_id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM meetings WHERE id = ?"
        params: list[Any] = [meeting_id]
        if company_id is not None:
            sql += " AND company_id = ?"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"meeting {meeting_id} was not found")
        return self._meeting_row(row)

    def list_meetings(self, *, company_id: int | None = None, prospect_id: int | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if company_id is not None:
            clauses.append("company_id = ?")
            params.append(company_id)
        if prospect_id is not None:
            clauses.append("prospect_id = ?")
            params.append(prospect_id)
        where = _where_clause(clauses)
        rows = self.connection.execute(
            f"SELECT * FROM meetings{where} ORDER BY id", params
        ).fetchall()
        return [self._meeting_row(r) for r in rows]

    def update_meeting(self, meeting_id: int, *, title: str | None = None, scheduled_at: str | None = None, timezone: str | None = None, agenda: str | None = None, notes: str | None = None, status: str | None = None, created_by: str | None = None) -> dict[str, Any]:
        pending = {k: v for k, v in locals().items() if v is not None and k != "self" and k != "meeting_id"}
        if not pending:
            raise ValidationError("No updatable fields supplied", errors=["expect at least one of title, scheduled_at, timezone, agenda, notes, status, created_by"])
        set_clauses = {
            "title": "title = ?",
            "scheduled_at": "scheduled_at = ?",
            "timezone": "timezone = ?",
            "agenda": "agenda = ?",
            "notes": "notes = ?",
            "status": "status = ?",
            "created_by": "created_by = ?",
        }
        # Always refresh the last-updated timestamp.
        set_keys = list(pending.keys())
        sql = "UPDATE meetings SET " + ", ".join(set_clauses[k] for k in set_keys) + ", updated_at = ? WHERE id = ?"
        values = [pending[k] for k in set_keys] + [utc_now(), meeting_id]
        self.connection.execute(sql, values)
        self.connection.commit()
        return self.get_meeting(meeting_id)

    def cancel_meeting(self, meeting_id: int, *, company_id: int | None = None) -> dict[str, Any]:
        return self._transition_meeting(meeting_id, "CANCELLED", company_id=company_id)

    def complete_meeting(self, meeting_id: int, *, company_id: int | None = None) -> dict[str, Any]:
        return self._transition_meeting(meeting_id, "COMPLETED", company_id=company_id)

    def no_show_meeting(self, meeting_id: int, *, company_id: int | None = None) -> dict[str, Any]:
        return self._transition_meeting(meeting_id, "NO_SHOW", company_id=company_id)

    def _transition_meeting(self, meeting_id: int, target: str, *, company_id: int | None = None) -> dict[str, Any]:
        """Move a SCHEDULED meeting to COMPLETED, CANCELLED or NO_SHOW.

        Ownership comes from the meeting's own ``company_id``, so a meeting keeps
        its lifecycle after its prospect row is removed.
        """
        meeting = self.get_meeting(meeting_id, company_id=company_id)
        if meeting["status"] != "SCHEDULED":
            raise ValidationError(
                f"cannot move meeting {meeting_id} to {target}: status is {meeting['status']!r}",
                errors=["invalid_status"],
            )
        return self.update_meeting(meeting_id, status=target)

    def _meeting_row(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["send_performed"] = bool(d.pop("send_performed"))
        # A detached meeting outlived its prospect but keeps its company.
        d["detached"] = d["prospect_id"] is None
        return d

    def list_client_requirements(
        self, prospect_id: int | None = None, *, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if prospect_id is not None:
            clauses.append("prospect_id = ?")
            params.append(prospect_id)
        if company_id is not None:
            clauses.append(PROSPECT_COMPANY_PREDICATE)
            params.append(company_id)
        where = _where_clause(clauses)
        cur = self.connection.execute(
            f"SELECT * FROM client_requirements{where} ORDER BY id", params
        )
        return [self._requirement_row(r) for r in cur.fetchall()]

    def update_client_requirement(self, id: int, body_json: str | None = None, document_version: int | None = None, status: str | None = None, approval_json: str | None = None, created_by: str | None = None) -> dict[str, Any]:
        pending = {k: v for k, v in locals().items() if v is not None and k != "self" and k != "id"}
        if not pending:
            raise ValidationError("No updatable fields supplied", errors=["expect at least one of body_json, document_version, status, approval_json, created_by"])
        set_clauses = {
            "body_json": "body_json = ?",
            "document_version": "document_version = ?",
            "status": "status = ?",
            "approval_json": "approval_json = ?",
            "created_by": "created_by = ?",
        }
        # Always refresh the last-updated timestamp alongside any other field.
        set_keys = list(pending.keys())
        # Always refresh the last-updated timestamp alongside any other field.
        sql = "UPDATE client_requirements SET " + ", ".join(set_clauses[k] for k in set_keys) + ", updated_at = ? WHERE id = ?"
        values = [pending[k] for k in set_keys] + [utc_now(), id]
        self.connection.execute(sql, values)
        self.connection.commit()
        return self.get_client_requirement(id)

    # ------------------------------------------------------------------ #
    # Proposals (SOW) and invoices (payments)                              #
    # ------------------------------------------------------------------ #

    def create_proposal(self, prospect_id: int, title: str, client_json: str, status: str = "DRAFT", content_hash: str | None = None, scope_json: str | None = None, created_by: str | None = None) -> dict[str, Any]:
        now = utc_now()
        if content_hash is not None and not isinstance(content_hash, str):
            raise ValidationError("content_hash must be a string")
        self.connection.execute(
            "INSERT INTO proposals (prospect_id, title, client_json, scope_json, content_hash, status, created_by, created_at, updated_at, send_performed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (prospect_id, title, client_json or "", scope_json or "", content_hash, status, created_by, now, now),
        )
        self.connection.commit()
        return self.get_proposal(int(self.connection.execute("SELECT last_insert_rowid()").fetchone()[0]))

    def get_proposal(self, id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM proposals WHERE id = ?"
        params: list[Any] = [id]
        if company_id is not None:
            sql += f" AND {PROSPECT_COMPANY_PREDICATE}"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"proposal {id} was not found")
        return self._proposal_row(row)

    def list_proposals(
        self, prospect_id: int | None = None, *, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if prospect_id is not None:
            clauses.append("prospect_id = ?")
            params.append(prospect_id)
        if company_id is not None:
            clauses.append(PROSPECT_COMPANY_PREDICATE)
            params.append(company_id)
        where = _where_clause(clauses)
        cur = self.connection.execute(
            f"SELECT * FROM proposals{where} ORDER BY id", params
        )
        return [self._proposal_row(r) for r in cur.fetchall()]

    def get_proposal_raw(self, id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM proposals WHERE id = ?"
        params: list[Any] = [id]
        if company_id is not None:
            sql += f" AND {PROSPECT_COMPANY_PREDICATE}"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"proposal {id} was not found")
        return {
            "id": row["id"],
            "prospect_id": row["prospect_id"],
            "title": row["title"],
            "client_json": row["client_json"],
            "status": row["status"],
            "content_hash": row["content_hash"],
            "scope_json": row["scope_json"],
            "body_json": row["body_json"],
            "approval_json": row["approval_json"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "send_performed": row["send_performed"],
        }

    def update_proposal(self, id: int, title: str | None = None, body_json: str | None = None, status: str | None = None, approval_json: str | None = None, created_by: str | None = None) -> dict[str, Any]:
        pending = {k: v for k, v in locals().items() if v is not None and k != "self" and k != "id"}
        if not pending:
            raise ValidationError("No updatable fields supplied", errors=["expect at least one of title, body_json, status, approval_json, created_by"])
        set_clauses = {
            "title": "title = ?",
            "body_json": "body_json = ?",
            "status": "status = ?",
            "approval_json": "approval_json = ?",
            "created_by": "created_by = ?",
        }
        values = [pending[k] for k in pending if k in set_clauses] + [id]
        self.connection.execute(f"UPDATE proposals SET {', '.join(set_clauses[k] for k in pending)} WHERE id = ?", values)
        self.connection.commit()
        return self.get_proposal(id)

    @staticmethod
    def validate_proposal_transition(current_status: str, requested_status: str, *, field_name: str = "proposal status") -> tuple[str, str]:
        PROPOSAL_TRANSITIONS: dict[str, tuple[str, ...]] = {
            "DRAFT": ("READY_FOR_REVIEW", "APPROVED", "REJECTED", "EXPIRED", "SENT"),
            "READY_FOR_REVIEW": ("APPROVED", "REJECTED", "EXPIRED"),
            "APPROVED": ("SENT", "REJECTED", "EXPIRED"),
            "SENT": ("ACCEPTED", "REJECTED", "EXPIRED"),
            "ACCEPTED": (),
            "REJECTED": (),
            "EXPIRED": (),
        }
        if current_status not in PROPOSAL_TRANSITIONS:
            raise ValidationError(f"{field_name} has an unknown current state {current_status!r}")
        if requested_status not in PROPOSAL_TRANSITIONS:
            raise ValidationError(f"{field_name} has an unsupported state {requested_status!r}")
        if requested_status == current_status:
            return current_status, requested_status
        if requested_status not in PROPOSAL_TRANSITIONS[current_status]:
            raise ValidationError(f"invalid {field_name} transition from {current_status} to {requested_status}")
        return current_status, requested_status

    def update_invoice(self, id: int, amount: int | None = None, currency: str | None = None, status: str | None = None, payment_reference: str | None = None, provider_call_performed: int | None = None, created_by: str | None = None) -> dict[str, Any]:
        pending = {k: v for k, v in locals().items() if v is not None and k != "self" and k != "id"}
        if not pending:
            raise ValidationError("No updatable fields supplied", errors=["expect at least one of amount, currency, status, payment_reference, provider_call_performed, created_by"])
        set_clauses = {
            "amount": "amount = ?",
            "currency": "currency = ?",
            "status": "status = ?",
            "payment_reference": "payment_reference = ?",
            "provider_call_performed": "provider_call_performed = ?",
            "created_by": "created_by = ?",
        }
        values = [pending[k] for k in pending if k in set_clauses] + [id]
        self.connection.execute(f"UPDATE invoices SET {', '.join(set_clauses[k] for k in pending)} WHERE id = ?", values)
        self.connection.commit()
        return self.get_invoice(id)

    def create_invoice(self, proposal_id: int, amount: int, currency: str = "INR", status: str = "PENDING", created_by: str | None = None) -> dict[str, Any]:
        now = utc_now()
        self.connection.execute(
            "INSERT INTO invoices (proposal_id, amount, currency, status, created_by, created_at, updated_at, send_performed) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (proposal_id, amount, currency, status, created_by, now, now),
        )
        self.connection.commit()
        return self.get_invoice(int(self.connection.execute("SELECT last_insert_rowid()").fetchone()[0]))

    def list_invoices(
        self, proposal_id: int | None = None, *, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if proposal_id is not None:
            clauses.append("proposal_id = ?")
            params.append(proposal_id)
        if company_id is not None:
            clauses.append(PROPOSAL_COMPANY_PREDICATE)
            params.append(company_id)
        where = _where_clause(clauses)
        cur = self.connection.execute(f"SELECT * FROM invoices{where} ORDER BY id", params)
        return [self._invoice_row(r) for r in cur.fetchall()]

    def get_invoice(self, id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM invoices WHERE id = ?"
        params: list[Any] = [id]
        if company_id is not None:
            # Another tenant's invoice must be indistinguishable from a missing one.
            sql += f" AND {PROPOSAL_COMPANY_PREDICATE}"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"invoice {id} was not found")
        return self._invoice_row(row)

    @staticmethod
    def _requirement_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["approval"] = json.loads(d.pop("approval_json")) if d.get("approval_json") else {}
        return d

    @staticmethod
    def _invoice_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["provider_call_performed"] = bool(d.get("provider_call_performed"))
        return d

    # ---------------------------------------------------------------- #
    # Client portal — read-only client views                            #
    # ---------------------------------------------------------------- #

    def list_portal_prospects(self, client_id: int | None = None) -> list[dict[str, Any]]:
        if client_id is not None:
            prospects = self.connection.execute(
                "SELECT * FROM prospects WHERE company_id = ? ORDER BY id", (client_id,)
            ).fetchall()
        else:
            prospects = self.connection.execute("SELECT * FROM prospects ORDER BY id").fetchall()
        return self._enrich_prospects([self._portal_prospect_row(r) for r in prospects])

    def list_portal_proposals(self, client_id: int | None = None) -> list[dict[str, Any]]:
        if client_id is not None:
            cur = self.connection.execute(
                "SELECT * FROM proposals WHERE prospect_id IN (SELECT id FROM prospects WHERE company_id = ?)",
                (client_id,),
            )
        else:
            cur = self.connection.execute("SELECT * FROM proposals ORDER BY id")
        return [self._proposal_row(r) for r in cur.fetchall()]

    def list_portal_invoices(self, client_id: int | None = None) -> list[dict[str, Any]]:
        if client_id is not None:
            cur = self.connection.execute(
                "SELECT * FROM invoices WHERE proposal_id IN (SELECT id FROM proposals WHERE prospect_id IN (SELECT id FROM prospects WHERE company_id = ?))",
                (client_id,),
            )
        else:
            cur = self.connection.execute("SELECT * FROM invoices ORDER BY id")
        return [self._invoice_row(r) for r in cur.fetchall()]

    def list_portal_requirements(self, client_id: int | None = None) -> list[dict[str, Any]]:
        if client_id is not None:
            cur = self.connection.execute(
                "SELECT * FROM client_requirements WHERE prospect_id IN (SELECT id FROM prospects WHERE company_id = ?) ORDER BY document_version DESC",
                (client_id,),
            )
        else:
            cur = self.connection.execute("SELECT * FROM client_requirements ORDER BY document_version DESC")
        return [self._portal_requirement_row(r) for r in cur.fetchall()]

    @staticmethod
    def _portal_requirement_row(row: sqlite3.Row) -> dict[str, Any]:
        """Flatten a requirements row into the client-facing document view.

        The stored row keeps the whole document in ``body_json``; the portal
        exposes only the fields its response model declares.
        """
        d = dict(row)
        body = json.loads(d.get("body_json") or "{}")
        return {
            "id": d["id"],
            "document_version": d["document_version"],
            "status": d["status"],
            "business_problem": body.get("business_problem") or {},
            "created_by": d["created_by"],
            "created_at": d["created_at"],
        }

    def list_portal_outages(self, client_id: int | None = None) -> list[dict[str, Any]]:
        # The row mapper reports the owning company, so the company name has to
        # be joined in rather than read off the draft table.
        sql = """
            SELECT d.*, c.name AS company_name
            FROM outreach_drafts d
            JOIN prospects p ON p.id = d.prospect_id
            JOIN companies c ON c.id = p.company_id
        """
        params: list[Any] = []
        if client_id is not None:
            sql += " WHERE p.company_id = ?"
            params.append(client_id)
        sql += " ORDER BY d.id DESC"
        cur = self.connection.execute(sql, params)
        return [self._outage_row(r) for r in cur.fetchall()]

    # ---------------------------------------------------------------- #
    # Analytics                                                          #
    # ---------------------------------------------------------------- #

    def pipeline_overview(self, *, company_id: int | None = None) -> dict[str, Any]:
        """Per-stage prospect counts and summed ``fit_score`` for one tenant.

        ``value_by_stage`` and ``total_value`` are score mass (0-100 per lead),
        not currency; ``total_value`` is the sum of the per-stage values.
        """
        sql = "SELECT lead_status, fit_score FROM prospects"
        params: list[Any] = []
        if company_id is not None:
            sql += " WHERE company_id = ?"
            params.append(company_id)
        total_prospects = 0
        total_active = 0
        total_value = 0
        stages: dict[str, dict[str, int]] = {}
        for row in self.connection.execute(sql + " ORDER BY id", params).fetchall():
            total_prospects += 1
            if row["lead_status"] in ("qualified", "verified", "won"):
                total_active += 1
            try:
                value = int(row["fit_score"] or 0)
            except (TypeError, ValueError):
                value = 0
            stage = stages.setdefault(
                row["lead_status"] or "new", {"count": 0, "value_by_stage": 0}
            )
            stage["count"] += 1
            stage["value_by_stage"] += value
            total_value += value
        return {
            "stages": [{"stage": name, **stages[name]} for name in sorted(stages)],
            "total_prospects": total_prospects,
            "total_active": total_active,
            "total_value": total_value,
        }

    def revenue_overview(self, *, company_id: int | None = None) -> list[dict[str, Any]]:
        # Aggregate invoices into booked/value periods for the client-facing view.
        periods: dict[str, dict[str, int]] = {}
        sql = "SELECT * FROM invoices WHERE status = 'PAID'"
        params: list[Any] = []
        if company_id is not None:
            sql += f" AND {PROPOSAL_COMPANY_PREDICATE}"
            params.append(company_id)
        for row in self.connection.execute(sql + " ORDER BY id", params).fetchall():
            try:
                day = int(row["id"] % 28) + 1
            except (TypeError, ValueError):
                day = 1
            period = f"day_{day}"
            periods.setdefault(period, {"booked": 0, "recognized": 0})
            try:
                amt = int(row["amount"] or 0)
            except (TypeError, ValueError):
                amt = 0
            periods[period]["booked"] += amt
        return [
            {"period": p, "booked": b.get("booked", 0), "recognized": b.get("recognized", 0)}
            for p, b in sorted(periods.items())
        ]

    @staticmethod
    def _portal_prospect_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "company_id": row["company_id"],
            "contact_name": row["contact_name"],
            "contact_role": row["contact_role"],
            "contact_channel": row["contact_channel"],
            "verified_status": row["verified_status"],
            "channel_permission_status": row["channel_permission_status"],
            "opt_out": row["opt_out"],
            "lead_status": row["lead_status"],
            "created_at": row["created_at"],
        }

    def _enrich_prospects(self, prospects: list[dict]) -> list[dict]:
        enriched: list[dict] = []
        for prospect in prospects:
            company = self.get_company(prospect["company_id"])
            c = company or {}
            enriched.append({
                **prospect,
                "company_name": c.get("name") or "",
                "name": c.get("name") or "",
                "website": c.get("website"),
                "region": c.get("region") or "",
                "industry": c.get("industry") or "",
                "normalized_domain": c.get("normalized_domain"),
            })
        return enriched

    @staticmethod
    def _outage_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "prospect_id": row["prospect_id"],
            "company_name": row["company_name"],
            "channel": row["channel"],
            "subject": row["subject"],
            "content": row["content"],
            "status": row["status"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "send_performed": bool(row["send_performed"]),
        }

    @staticmethod
    def _proposal_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        return {
            "id": d["id"],
            "prospect_id": d["prospect_id"],
            "title": d["title"],
            "status": d["status"],
            "content_hash": d["content_hash"],
            "scope_json": json.loads(d["scope_json"]) if d.get("scope_json") else None,
            "approval": json.loads(d["approval_json"]) if d.get("approval_json") else None,
            "client": json.loads(d["client_json"]) if d.get("client_json") else None,
            "body_json": d.get("body_json"),
            "created_by": d["created_by"],
            "created_at": d["created_at"],
            "updated_at": d["updated_at"],
            "send_performed": bool(d["send_performed"]),
        }

    # ---------------------------------------------------------------- #
    # Support tickets                                                    #
    # ---------------------------------------------------------------- #

    def create_support_ticket(self, subject: str, body: str, priority: str, channel: str, created_by: str | None = None, *, company_id: int | None = None) -> dict[str, Any]:
        now = utc_now()
        self.connection.execute(
            "INSERT INTO support_tickets (subject, body, priority, channel, created_by, company_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (subject, body, priority, channel, created_by, company_id, now, now),
        )
        self.connection.commit()
        return self.get_support_ticket(int(self.connection.execute("SELECT last_insert_rowid()").fetchone()[0]))

    def list_support_tickets(
        self, status: str | None = None, *, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if company_id is not None:
            clauses.append("company_id = ?")
            params.append(company_id)
        where = _where_clause(clauses)
        cur = self.connection.execute(
            f"SELECT * FROM support_tickets{where} ORDER BY id DESC", params
        )
        return [self._ticket_row(r) for r in cur.fetchall()]

    def get_support_ticket(self, id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM support_tickets WHERE id = ?"
        params: list[Any] = [id]
        if company_id is not None:
            sql += " AND company_id = ?"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"support ticket {id} was not found")
        return self._ticket_row(row)

    def update_support_ticket(self, id: int, status: str | None = None, owner: str | None = None, resolved_at: str | None = None) -> dict[str, Any]:
        pending = {k: v for k, v in locals().items() if v is not None and k != "self" and k != "id"}
        if not pending:
            raise ValidationError("No updatable fields supplied", errors=["expect at least one of status, owner, resolved_at"])
        set_clauses = {"status": "status = ?", "owner": "owner = ?", "resolved_at": "resolved_at = ?"}
        values = [pending[k] for k in pending if k in set_clauses] + [id]
        self.connection.execute(
            f"UPDATE support_tickets SET {', '.join(set_clauses[k] for k in pending)} WHERE id = ?", values
        )
        self.connection.commit()
        return self.get_support_ticket(id)

    @staticmethod
    def _ticket_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "subject": row["subject"],
            "body": row["body"],
            "priority": row["priority"],
            "status": row["status"],
            "owner": row["owner"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "resolved_at": row["resolved_at"],
        }

    # ---------------------------------------------------------------- #
    # Renewals                                                           #
    # ---------------------------------------------------------------- #

    def create_renewal(self, proposal_id: int, invoice_id: int, expected_value: int, currency: str, renewal_due: str, support_scope: str | None = None, created_by: str | None = None, *, company_id: int | None = None) -> dict[str, Any]:
        if company_id is not None:
            # A renewal may only be attached to records the caller's company owns.
            self.get_proposal(proposal_id, company_id=company_id)
            self.get_invoice(invoice_id, company_id=company_id)
        now = utc_now()
        self.connection.execute(
            "INSERT INTO renewals (proposal_id, invoice_id, expected_value, currency, renewal_due, support_scope, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (proposal_id, invoice_id, expected_value, currency, renewal_due, support_scope, created_by, now, now),
        )
        self.connection.commit()
        return self.get_renewal(int(self.connection.execute("SELECT last_insert_rowid()").fetchone()[0]))

    def list_renewals(
        self, proposal_id: int | None = None, *, company_id: int | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if proposal_id is not None:
            clauses.append("r.proposal_id = ?")
            params.append(proposal_id)
        if company_id is not None:
            clauses.append("pr.company_id = ?")
            params.append(company_id)
        where = _where_clause(clauses)
        rows = self.connection.execute(
            RENEWAL_SELECT + where + " ORDER BY r.id", params
        ).fetchall()
        return [self._renewal_row(r) for r in rows]

    def get_renewal(self, id: int, *, company_id: int | None = None) -> dict[str, Any]:
        sql = RENEWAL_SELECT + " WHERE r.id = ?"
        params: list[Any] = [id]
        if company_id is not None:
            sql += " AND pr.company_id = ?"
            params.append(company_id)
        row = self.connection.execute(sql, params).fetchone()
        if row is None:
            raise NotFoundError(f"renewal {id} was not found")
        return self._renewal_row(row)

    # ------------------------------------------------------------------ #
    # Backup / restore                                                   #
    # ---------------------------------------------------------------- #

    def write_probe(self) -> WriteProbe:
        """Report whether this database accepts writes, without changing it.

        The probe itself lives in :mod:`media_house.probe` because the identity
        store and the job queue answer the same readiness question; see
        :func:`media_house.probe.probe_write` for why it needs a private
        connection and why a held lock is reported as contended, not broken.
        """
        return probe_write(self.database, self.connection)

    def backup(self, path: str | os.PathLike[str]) -> dict[str, Any]:
        """Create a consistent copy of the live database file using the SQLite
        online backup API.

        The source connection is not shared with the destination, so the
        destination is a point-in-time snapshot, not a live duplicate.
        """
        # Refuse to snapshot a database onto itself.  The destination is
        # opened for writing, so copying the same real file in place would
        # truncate and corrupt both the source and the backup file.
        path = os.fspath(path)
        if self.database not in {"", ":memory:"}:
            resolved = os.path.realpath(self.database)
            if os.path.exists(resolved) and os.path.realpath(path) == resolved:
                raise SelfBackupError(
                    "refusing to back up a database onto itself: "
                    "source and destination resolve to the same file"
                )
        target = sqlite3.connect(path)
        target.row_factory = sqlite3.Row
        try:
            self.connection.backup(target)
            # The live store runs in WAL mode, and the copy inherits it. A
            # backup that is a file plus a -wal is not the single file the
            # restore path expects, so the copy is folded back into one.
            make_self_contained(target)
            # A copy takes the umask's mode, and the CRM store holds contact
            # and commercial data, so it is not left group/world readable.
            os.chmod(path, DATABASE_FILE_MODE)
            tables = list(target.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall())
            return {
                "source": self.database,
                "destination": path,
                "tables": [r["name"] for r in tables],
                "count": len(tables),
            }
        finally:
            target.close()

    def restore(self, source: str | os.PathLike[str], *, destination: str,
                validate: bool = True) -> dict[str, Any]:
        """Restore a backup into a NEW SQLite database.

        The restore never overwrites an existing database file; it fails
        closed with a ValidationError if the destination already exists.
        """
        source = os.fspath(source)
        destination = os.fspath(destination)
        if not os.path.exists(source):
            raise NotFoundError(f"backup not found: {source}")
        if os.path.exists(destination):
            raise ValidationError(
                f"restore target already exists; refusing to overwrite: {destination}"
            )
        backup_conn = None
        target_conn = None
        try:
            backup_conn = sqlite3.connect(source)
            backup_conn.row_factory = sqlite3.Row
            rows = list(backup_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall())
            if not rows:
                raise ValidationError("backup contains no tables; not a valid store snapshot")
            target_conn = sqlite3.connect(destination)
            target_conn.isolation_level = None
            target_conn.execute("PRAGMA foreign_keys = ON")
            try:
                backup_conn.backup(target_conn)
                # Same reason as ``backup``: a restored file must stand alone.
                make_self_contained(target_conn)
            finally:
                target_conn.close()
            # Keep the backup's owner-only mode on the restored file too.
            os.chmod(destination, DATABASE_FILE_MODE)
        finally:
            if backup_conn is not None:
                backup_conn.close()
        if validate:
            self.connection.close()
            self.connection = sqlite3.connect(destination)
            self.connection.row_factory = sqlite3.Row
            configure_connection(self.connection, database=destination)
            self.connection.execute("PRAGMA foreign_keys = ON")
            integrity = self.connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                self.connection.close()
                raise ValidationError(
                    f"restored database failed SQLite integrity check: {integrity}"
                )
            self._ensure_meetings_schema()
            self._ensure_support_tickets_schema()
            # The store now points at the restored file so subsequent reads
            # touch the recovered data.
            self.database = destination
        return {"source": source, "destination": destination, "restored": True}

    @staticmethod
    def _renewal_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "invoice_id": row["invoice_id"],
            "proposal_id": row["proposal_id"],
            "company_name": row["company_name"],
            "expected_value": row["expected_value"],
            "currency": row["currency"],
            "status": row["status"],
            "renewal_due": row["renewal_due"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
