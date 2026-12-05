# Paid Pilot Plan — Media House (Maharashtra)

**Unvalidated draft. No customer interviews have been conducted. No pricing has
been validated. No prospects have been contacted. This plan defines a narrow
workflow the existing code can support and the decisions the founder must make
before any pilot starts.**

---

## 1. One narrow workflow the existing code can support

**Lead → qualification → proposal draft → approval → (manual) invoice/payment
handoff.** This is the smallest revenue-relevant loop and it already exists as
local SQLite stores:

- `prospects` (company + region + industry) — `companies`
- `source_evidence` (source URL, researcher, observation time, notes)
- `outreach_drafts` — `status = PENDING_APPROVAL`, `send_performed = 0`
- `proposals` / `invoices` — draft and record offers manually
- `audit_events` — record what a human did

**What is automated:**
- Synthetic lead import from CSV/JSON fixtures
- Website-domain and company+region deduplication
- Source evidence capture (URL, time, researcher, reasoning)
- Fit scoring with stored reasons
- Outreach draft creation and human approval workflow (no send)

**What is manual:**
- Discovery (no live network in CI; any live query is operator-confirmed)
- Outbound message sending (approval records `send_performed = false`)
- Proposal/SOW/invoice creation
- Payment capture (manual, no real payment processing)
- All external action and per-customer communication

**Out of scope:** live calling, WhatsApp/email sending, payments, AI coding-agent
handoff, project/task generation, renewals, support, analytics dashboards.

---

## 2. Two-to-four-week pilot proposal

### Week 1 — Define the single ICP and the pain
- One Maharashtra industrial-services company segment (for example, formwork
  manufacturers, stone-processing units, or distillery maintenance teams).
- One specific pain the pilot addresses, described as a hypothesis.
- No customer data is created or imported yet.

### Week 2 — Build the narrow synthetic workflow
- Import a small set of public-domain or operator-created synthetic rows.
- Run the offline discovery workflow only; no live network unless an operator
  confirms a narrow, reviewable request.
- Generate outreach drafts and approve them as `send_performed = false`.

### Week 3 — Proposal/SOW → invoice → payment handoff
- Create a proposal and an invoice for a single synthetic target.
- Record the approval and the payment-reference state.
- Test the full loop without real money or real customers.

### Week 4 — Review and decide
- Measure against the success criteria.
- Decide stop/go based on the criteria in section 4.

---

## 3. Discovery interview script (Maharashtra industrial-service)

**Purpose:** learn the pain, not sell the product. No outreach is being made.
These questions are for a short, consent-based conversation, now or in a pilot.

**Intro (verbal consent, then record):**
“I’m checking whether a narrow workflow for [segment] is worth building.
I will take brief notes, ask 5–8 questions, and will not sell anything. Can I
proceed, and may I record this conversation with your permission?”*

**Questions (pick 3–5 for a 15-minute call):**
1. Who is “industrial-services” for you — which company type and region?
2. What is the most painful part of moving a lead from research to a proposal?
3. How much time is spent per lead before any proposal is started?
4. What do you do now when a lead claims fit but a proposal is never sent?
5. How do you currently record source evidence and who visited which website?
6. What happens when a prospect says no — is there an opt-out or block?
7. What would make you trust a proposal enough to pay or approve it?

**End (capture):**
- Decision-maker, role, company, region
- Most painful step (as stated by them)
- One sentence you will use to decide stop/go
- Permission to contact in future (or not)

*Record only with explicit permission and store only with the customer's request.*

---

## 4. Pricing hypothesis (explicitly unvalidated)

**Not validated. No customer interviews. No paid quotes. No committed pricing.**

**Hypothesis A (formwork / masonry maintenance services):**
- A one-off SOW assessment: ₹15,000–₹30,000
- A monthly maintenance retainer: ₹15,000–₹30,000/month

**Hypothesis B (distillery / food-processing maintenance):**
- A quarterly service proposal: ₹40,000–₹80,000
- An annual support contract: ₹1,20,000–₹2,00,000/year

**Stop/go rule:** the pilot proceeds only if a single paying customer is
willing to sign a documented proposal and pay via bank transfer (or a payment
method being validated separately). Pricing is tested, not assumed.

---

## 5. Measurable success criteria and stop/go decision

**Success criteria (must all be true at the end):**
1. One narrow ICP is defined and written down.
2. A synthetic-only workflow runs end-to-end (offline discovery → proposal →
   approval → invoice state).
3. The workflow is recorded in `docs/PAID_PILOT_PLAN.md` with exact commands
   and results.
4. A pricing hypothesis exists and is labeled unvalidated.
5. At least one revenue-relevant pain is documented with the customer's own
   words (from discovery, not from the assistant).

**Stop conditions (any one ends the pilot):**
- No paid transaction is attempted.
- No customer discovery is conducted with consent.
- Any live network discovery is used without operator confirmation.
- Real customer data is processed without the founder's explicit approval.
- A security or privacy control is weakened (tenant isolation, approvals,
   audit, opt-outs, or blocks).

**Go conditions (all must be true):**
- Founder approves the pilot and the consent/record policy.
- The narrow workflow is verified with synthetic data only.
- The founder approves the pricing hypothesis as a testable assumption, not a
   fact.
- Audit events are recorded for approvals and sends.
- Opt-outs/blocks are sticky and discovery cannot promote leads to
   `verified`/`qualified`.

---

## 6. Customer consent, data handling, and human approval boundaries

**Consent:**
- Any conversation requires the customer's explicit permission to record.
- Data is only collected with the customer's request.

**Data handling:**
- Synthetic or public-domain data only for the pilot.
- No real customer data in the local build.
- Stopped-run data is deleted on the founder's instruction.

**Human approval boundaries:**
- Approvals require a non-machine human actor and `granted` / `not_required_confirmed`
  channel permission.
- Approval records `send_performed: false`.
- Discovery cannot promote leads to `verified`/`qualified`.
- Outbound messaging is never send_performed without a human approval record.

---

## 7. Unsupported features that must not be promised

1. Live calling, WhatsApp, or email sending (approval records `send_performed = false`).
2. Real payment processing or connected bank payments.
3. AI coding-agent project generation or task handoff.
4. Multi-tenant SaaS deployment (single SQLite DB, local-first; no PostgreSQL
   migration in this phase).
5. Production-ready backups as disaster recovery (backup/restore is synthetic
   and test-only until a restore drill is complete).
6. CI/CD or structured logging as a production observability platform.
7. Customer interviews, paid pilot evidence, or validated pricing/unit
   economics — none of these are conducted by the assistant.

---

## 8. Founder decisions required before implementation

1. The single Maharashtra ICP segment and geographic scope.
2. The single pain to solve, expressed as a hypothesis.
3. Whether a live network discovery query is ever used, and the operator
   confirmation process.
4. Whether pricing follows Hypothesis A, B, or a new hypothesis, and whether
   the founder validates it as testable.
5. Whether a customer consent/record policy is approved before any
   conversation.
6. Whether the pilot is stop/go at the end of Week 4 and who decides.
7. Whether any real customer data is ever processed (it must not be, without
   explicit founder approval).
