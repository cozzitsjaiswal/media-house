# Data Retention Proposal — Media House

**Draft for founder decision.** Not a legal or compliance document. No
records have been deleted or scheduled for deletion. This document exists to
create an explicit retention and deletion boundary before the pilot starts.

---

## 1. What this proposal covers

The local-first application stores five kinds of data. This proposal only
lists what exists now and what the operator must decide. It does not change
behavior: no deletion job, no retention policy, and no irreversible action is
implemented.

| Data kind | Where stored | Contains |
|---|---|---|
| Customer / company data | `companies` | name, region, industry, website/domain |
| Imported prospect data | `prospects`, `source_evidence`, `outreach_drafts` | lead records, validation notes, drafted outreach |
| Audit events | `audit_events` | actor, timestamp, target, outcome for sensitive actions |
| Financial / legal records | `service_packages`, `order_requests`, `payment_requests`, `proposals`, `invoices` | price, order, payment, invoice data |
| Support / renewal records | `support_tickets`, `renewals` | support interactions, renewal expectations |

---

## 2. Retention proposals (decision required)

### 2.1 Customer data (`companies`)

- **Decision needed:** delete or retain.
- **Default recommendation:** retain. Company name/region/industry is
  low-sensitivity but still personal data in aggregate.
- **Action to define:** export, then delete for a customer who asks.

### 2.2 Imported prospect data and source evidence

- **Decision needed:** delete or retain.
- **Default recommendation:** delete on customer request.
- **Action to define:** export prospect rows + `source_evidence` + `outreach_drafts`
  first; then confirm deletion of the company row and its cascade.
- **Manual records:** source evidence may include uploaded files or researcher
  notes. The export step must cover those attachments, not just rows.

### 2.3 Audit events (`audit_events`)

- **Decision needed:** retention period and deletion.
- **Default recommendation:** retain for a defined period (for example, 12
  months) or until the customer relationship ends. Audit events are the
  statement of what a human did and when.
- **Rationale:** audit events are the only record of approvals, so they are
  useful for disputes and onboarding checks. They must not be treated as
  customer data.

### 2.4 Financial / legal records (`service_packages`, `order_requests`,
`payment_requests`, `proposals`, `invoices`)

- **Decision needed:** this category overlaps accounting and tax requirements.
- **Default recommendation:** do NOT delete. Calendar versions, SOW, invoice,
  and payment evidence belong in a finance/accounting workflow that has its
  own retention policy.
- **Action:** route these tables to the customer’s accounting / legal team;
  do not implement a generic retention job.

### 2.5 Support / renewal records (`support_tickets`, `renewals`)

- **Decision needed:** retention period.
- **Default recommendation:** retain with the customer relationship. These are
  internal operational data.

---

## 3. Customer-requested export and deletion

The API currently has no export or deletion endpoints. Before any are added,
the following must be defined by the founder:

1. **Export format:** JSON export of `companies`, `prospects`, `source_evidence`,
   `outreach_drafts`, `service_packages`, `order_requests`, `payment_requests`,
   `proposals`, and `invoices`.
2. **Authorization:** deletion must require the logged-in principal to name the
   exact customer and an approval that is independent of the record owner.
3. **Cascade behavior:** deleting a company must cascade to `prospects`,
   `source_evidence`, `outreach_drafts`, and anything with `ON DELETE CASCADE`.
4. **Legal records:** the operator must not implement deletion for
   `invoices`, `payment_requests`, or `order_requests` without legal/accounting
   approval.

---

## 4. Backup retention and secure deletion

Backup retention is a separate concern. The SQLite online backup API is used
for consistency, but backup storage location and retention are not yet
configured.

- **Decision needed:** where backups are written, how long they are kept, and
  whether they are encrypted at rest.
- **Decision needed:** whether backup deletion requires the same
  customer-requested deletion authorization as the live database.
- **Do not conflate:** a backup file is not “deleted” when the live database is
  deleted. Backup retention must be managed explicitly.

---

## 5. Audit events and privacy

- **Current state:** `audit_events` records actor, timestamp, target, and
  outcome for sensitive actions (approvals, sends, permission changes).
- **Decision needed:** whether audit events are exported as part of customer
  data, and how long they are retained.
- **Do not log:** passwords, bearer tokens, secret keys, sensitive request
  bodies, or customer/prospect data.
- **Current gap:** there is no documented retention job. This proposal is the
  first step; implementation must follow founder decisions.

---

## 6. Unsupported / out of scope for this proposal

The following are explicitly not implemented and must not be inferred:

- An automated retention job.
- A customer self-service export or deletion interface.
- An audit log UI.
- Legal or tax advice about retention periods, GDPR, DPIA, or accounting law.
- Confirmation that any existing record will be deleted.

---

## 7. Founder decisions required before implementation

1. Whether customers may request export of prospect, evidence, and company data.
2. Whether customers may request deletion of prospect, evidence, and company
   data, and whether financial/legal records are included.
3. Retention period for `audit_events` and whether deletion requires
   manager-level approval.
4. Backup storage location, retention period, and whether backup deletion must
   be authorized separately.
5. Whether a new retention endpoint is needed, and its authorization model.
