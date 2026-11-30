"""Pydantic schemas for the Media House API.

Request and response models are strict and explicit; unknowns are rendered as
``unknown`` rather than implied, matching the data-safety rules of the core store.
"""

from __future__ import annotations

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from typing import Annotated, Literal

from media_house.normalization import normalize_token

# --------------------------------------------------------------------------- #
# Shared filters
# --------------------------------------------------------------------------- #

# Mirrors media_house.store.LEAD_STATUSES (a test keeps the two in step). The
# filter normalizes its input first, so ``?status=Qualified`` keeps working
# while an unknown value is a 422 instead of a silently empty list.
LeadStatusValue = Literal[
    "approved_to_contact",
    "blocked",
    "contacted",
    "discovery_complete",
    "draft_ready",
    "lost",
    "meeting_booked",
    "negotiation",
    "new",
    "nurture",
    "opted_out",
    "outreach_draft",
    "proposal_draft",
    "proposal_sent",
    "qualified",
    "replied",
    "researched",
    "suppressed",
    "unknown",
    "withdrawn",
    "won",
]


def _normalized_status_filter(value: str | None) -> str | None:
    """Normalize a status filter, keeping ``?status=`` meaning "no filter"."""
    if value is None:
        return None
    return normalize_token(value) or None


LeadStatusFilter = Annotated[LeadStatusValue | None, BeforeValidator(_normalized_status_filter)]

# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #


class CompanyCreate(BaseModel):
    name: str
    region: str
    industry: str
    website: str | None = None
    normalized_domain: str | None = None


class CompanyUpdate(BaseModel):
    name: str | None = None
    region: str | None = None
    industry: str | None = None
    website: str | None = None
    normalized_domain: str | None = None


class ProspectCreate(BaseModel):
    company_id: int
    company_name: str = "unknown"
    region: str = ""
    industry: str = ""
    website: str | None = None
    source_url: str | None = None
    source_checked_at: str | None = None
    verified_status: str = "new"
    fit_reason: str = "Source-supplied facts; customer need unknown."
    fit_confidence: float | None = None
    contact_name: str = "unknown"
    contact_role: str = "unknown"
    contact_channel: str = "unknown"
    contact_email: str = ""
    contact_phone: str = ""
    channel_permission_status: str = "unknown"
    opt_out: str | None = None
    lead_status: str | None = None
    last_contact_at: str | None = None
    next_action: str | None = None
    next_action_due: str | None = None
    notes: str = ""


class ProspectUpdate(BaseModel):
    verified_status: str | None = None
    fit_reason: str | None = None
    fit_confidence: float | None = None
    contact_name: str | None = None
    contact_role: str | None = None
    contact_channel: str | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    channel_permission_status: str | None = None
    opt_out: bool | None = None
    lead_status: str | None = None
    last_contact_at: str | None = None
    next_action: str | None = None
    next_action_due: str | None = None
    notes: str | None = None


class LeadStatusUpdate(BaseModel):
    lead_status: str


class LoginRequest(BaseModel):
    email: str
    password: str


class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str
    role: str = "viewer"
    company_id: int | None = None


class InvitationRequest(BaseModel):
    email: str
    name: str
    role: str = "viewer"
    company_id: int | None = None


class InvitationAcceptRequest(BaseModel):
    token: str
    password: str


class PasswordResetAcceptRequest(BaseModel):
    token: str
    password: str


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class RoleUpdateRequest(BaseModel):
    role: str


# --------------------------------------------------------------------------- #
# Response models
# --------------------------------------------------------------------------- #


class CompanyOut(BaseModel):
    id: int
    name: str
    normalized_name: str
    website: str | None
    normalized_domain: str | None
    region: str
    normalized_region: str
    industry: str
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class ProspectOut(BaseModel):
    id: int
    company_id: int
    company_name: str
    name: str
    website: str | None
    region: str
    industry: str
    normalized_domain: str | None
    verified_status: str
    fit_reason: str
    fit_confidence: float | None
    fit_score: int
    score_reasons: list[str]
    contact_name: str
    contact_role: str
    contact_channel: str
    contact_email: str
    contact_phone: str
    channel_permission_status: str
    opt_out: bool | None
    lead_status: str
    last_contact_at: str | None
    next_action: str | None
    next_action_due: str | None
    notes: str
    source_evidence_count: int
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class SourceEvidenceOut(BaseModel):
    id: int
    prospect_id: int
    source_url: str
    observed_at: str
    researcher: str
    verified_status: str
    fit_reason: str
    notes: str
    recorded_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class DraftOut(BaseModel):
    id: int
    prospect_id: int
    company_name: str
    channel: str
    subject: str
    content: str
    status: str
    created_by: str
    created_at: str
    approved_by: str | None
    approved_at: str | None
    send_performed: bool
    contact_email: str = ""
    contact_phone: str = ""
    lead_status: str
    opt_out: bool | None
    channel_permission_status: str
    contact_channel: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class PackageOut(BaseModel):
    id: int
    name: str
    description: str
    price_amount: int
    currency: str
    active: bool
    delivery_notes: str
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class OrderOut(BaseModel):
    id: int
    prospect_id: int
    company_name: str
    package_id: int
    package_name: str
    amount: int
    currency: str
    status: str
    requested_by: str
    notes: str
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class PaymentOut(BaseModel):
    id: int
    order_id: int
    amount: int
    currency: str
    status: str
    provider_reference: str | None
    payment_link: str | None
    upi_uri: str | None
    provider_call_performed: bool
    created_by: str
    created_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class AuditOut(BaseModel):
    id: int
    actor: str
    action: str
    object_type: str
    object_id: int | None
    occurred_at: str
    metadata: dict[str, object]
    send_performed: bool

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class PackageCreate(BaseModel):
    name: str
    description: str
    price_amount: int
    currency: str = "INR"
    active: bool = True
    delivery_notes: str = ""


class OrderCreate(BaseModel):
    package_id: int
    notes: str = ""


class PaymentCreate(BaseModel):
    order_id: int | None = None
    provider_reference: str | None = None
    payment_link: str | None = None
    upi_uri: str | None = None


# --------------------------------------------------------------------------- #
# Client requirements document (client_requirements schema.json)
# --------------------------------------------------------------------------- #

class Client(BaseModel):
    business_name: str
    industry: str
    region: str | None = None
    preferred_languages: list[str] = []
    decision_maker_role: str | None = None


class Requirement(BaseModel):
    id: str
    status: Literal["CLIENT_STATED", "OBSERVED", "PROPOSED", "ASSUMPTION", "OPEN_QUESTION", "APPROVED", "OUT_OF_SCOPE"]
    description: str
    priority: Literal["MUST", "SHOULD", "COULD", "WONT"]
    acceptance_test: str
    notes: str | None = None


class AcceptanceCriterion(BaseModel):
    id: str
    steps: list[str]
    expected_result: str
    evidence: str | None = None


class DataHandling(BaseModel):
    hosting_mode: Literal["CLIENT_HOSTED", "CLIENT_LOCAL", "MEDIA_HOUSE_MANAGED", "HYBRID", "UNDECIDED"]
    data_categories: list[str]
    external_processors: list[str]
    retention: str
    export_and_deletion: str
    health_data_in_scope: bool | None = None


class Commercial(BaseModel):
    currency: str = "INR"
    setup_fee: float | None = None
    recurring_fee: float | None = None
    payment_milestones: list[str] = []
    support_scope: str | None = None


class ClientRequirementsCreate(BaseModel):
    client: Client | None = None
    document_version: int = Field(ge=1)
    status: Literal["DRAFT", "NEEDS_CLARIFICATION", "READY_FOR_REVIEW", "APPROVED", "SUPERSEDED"] = "DRAFT"
    approval: dict | None = None
    business_problem: dict
    goals: list[dict] = Field(default_factory=list)
    requirements: list[Requirement] = Field(default_factory=list)
    scope: dict
    data_handling: DataHandling
    integrations: list[dict] = Field(default_factory=list)
    ai_constraints: dict | None = None
    commercial: Commercial | None = None
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    open_questions_and_risks: list[str] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")


# --------------------------------------------------------------------------- #
# Proposals (SOW) and invoices (payments)
# --------------------------------------------------------------------------- #


class ProposalUpdate(BaseModel):
    title: str | None = None
    prospect_id: int | None = None
    client: dict | None = None
    body: dict | None = None
    scope: dict | None = None
    status: str | None = None
    approval: dict | None = None


class ProposalOut(BaseModel):
    id: int
    prospect_id: int
    title: str
    status: str
    content_hash: str | None
    scope_json: dict | None
    approval: dict | None
    client: dict | None
    created_by: str | None
    created_at: str
    updated_at: str
    send_performed: bool

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class ProposalCreate(BaseModel):
    title: str
    prospect_id: int
    client: dict | None = None
    body: dict | None = None
    scope: dict | None = None
    status: str = "DRAFT"


class InvoiceOut(BaseModel):
    id: int
    proposal_id: int
    amount: int
    currency: str
    status: str
    payment_reference: str
    provider_call_performed: bool
    created_by: str | None
    created_at: str
    send_performed: bool

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class InvoiceCreate(BaseModel):
    proposal_id: int
    amount: int
    currency: str = "INR"
    status: str = "PENDING"


# --------------------------------------------------------------------------- #
# Client portal (read-only views for clients)
# --------------------------------------------------------------------------- #


class PortalProspectOut(BaseModel):
    id: int
    company_id: int
    company_name: str
    name: str
    website: str | None
    region: str
    industry: str
    verified_status: str
    channel_permission_status: str
    opt_out: bool | None
    lead_status: str
    created_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class PortalProposalOut(BaseModel):
    id: int
    title: str
    status: str
    approval: dict | None
    created_by: str | None
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class PortalInvoiceOut(BaseModel):
    id: int
    proposal_id: int
    amount: int
    currency: str
    status: str
    payment_reference: str
    provider_call_performed: bool
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class PortalRequirementOut(BaseModel):
    id: int
    document_version: int
    status: str
    business_problem: dict
    created_by: str
    created_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class PortalOutageOut(BaseModel):
    id: int
    prospect_id: int
    company_name: str
    channel: str
    subject: str
    content: str
    status: str
    created_by: str
    created_at: str
    send_performed: bool

    model_config = ConfigDict(from_attributes=True, extra="ignore")


# --------------------------------------------------------------------------- #
# Analytics
# --------------------------------------------------------------------------- #


class PipelineStageOut(BaseModel):
    """One lead-status stage of the pipeline.

    ``value_by_stage`` is the sum of ``fit_score`` for the stage's prospects: a
    0-100 lead-quality score mass, not a currency amount.
    """

    stage: str
    count: int
    value_by_stage: int


class PipelineOut(BaseModel):
    """Pipeline aggregates for one tenant.

    ``total_value`` is the same score mass as ``value_by_stage``, summed across
    every stage, so ``total_value == sum(stage.value_by_stage)``. It is a
    ``fit_score`` total, never money; booked money is ``/analytics/revenue``.
    """

    stages: list[PipelineStageOut]
    total_prospects: int
    total_active: int
    total_value: int


class RevenueBlockOut(BaseModel):
    period: str
    booked: int
    recognized: int


class AnalyticsOut(BaseModel):
    pipeline: PipelineOut
    revenue: list[RevenueBlockOut]
    proposal_count: int
    approved_proposal_count: int
    payouts: int
    payout_value: int
    created_at: str


# --------------------------------------------------------------------------- #
# Support tickets
# --------------------------------------------------------------------------- #


# Mirrors the support_tickets.status CHECK constraint.
SupportTicketStatus = Literal["open", "assigned", "resolved", "closed"]


class SupportTicketCreate(BaseModel):
    """A new support ticket.

    ``priority`` mirrors the support_tickets CHECK constraint, so a value the
    database would reject is a 422 at the edge instead of a 500. ``channel``
    carries no constraint in the schema and stays free text.
    """

    subject: str
    body: str
    priority: Literal["low", "medium", "high", "urgent"]
    channel: str


class SupportTicketUpdate(BaseModel):
    """A support-ticket write: at least one field, each from its known set.

    ``status`` mirrors the support_tickets CHECK constraint, so a value the
    database would reject is refused at the edge with a 422 instead.
    """

    status: SupportTicketStatus | None = None
    owner: str | None = None
    resolved_at: str | None = None

    model_config = ConfigDict(extra="forbid")


class SupportTicketOut(BaseModel):
    id: int
    subject: str
    body: str
    priority: str
    status: str
    owner: str | None
    created_by: str
    created_at: str
    updated_at: str
    resolved_at: str | None

    model_config = ConfigDict(from_attributes=True, extra="ignore")


# --------------------------------------------------------------------------- #
# Renewals
# --------------------------------------------------------------------------- #


class RenewalOut(BaseModel):
    id: int
    invoice_id: int
    proposal_id: int
    company_name: str
    expected_value: int
    currency: str
    status: str
    renewal_due: str | None
    created_by: str
    created_at: str
    updated_at: str

    model_config = ConfigDict(from_attributes=True, extra="ignore")


class RenewalCreate(BaseModel):
    proposal_id: int
    invoice_id: int
    expected_value: int
    currency: str
    renewal_due: str
    support_scope: str | None = None


# Rebuild pydantic models that reference forward-referenced/literal types.
ClientRequirementsCreate.model_rebuild()
AuditOut.model_rebuild() if "AuditOut" in globals() else None
