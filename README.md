# Media House revenue engine and lead discovery

This workspace contains a small Python 3.11 + SQLite lead pipeline and an
optional OpenStreetMap/Overpass discovery adapter. Both use only the standard
library. The supplied documentation under `media_house_complete_documentation/`
is retained; `docs/BASELINE_AUDIT.md` records the earlier, local-only baseline.

## Setup

The supported rebuild uses Python **3.11.13**, pinned in `.python-version`, and
[uv](https://docs.astral.sh/uv/) **0.13.0**. The application has no runtime
dependencies outside the Python standard library; `uv.lock` records the
resolved project metadata and empty runtime dependency set. Docker supplies
both pinned tools, so the container workflow is the simplest clean-machine
rebuild.

Meeting timezone validation uses the standard-library `zoneinfo` module and
therefore needs IANA timezone data on the host (present by default on
Ubuntu/Debian; otherwise install the `tzdata` package). The API refuses to
import if the database is missing, rather than falling back to the machine's
local zone.

On Ubuntu or Debian, install `pipx` for the pinned `uv` command-line tool:

```bash
sudo apt update
sudo apt install -y pipx
```

From the repository root:

```bash
pipx install 'uv==0.13.0'  # only if uv 0.13.0 is absent
export PATH="$HOME/.local/bin:$PATH"  # needed if ~/.local/bin is not already on PATH
uv python install 3.11.13
uv sync --locked
```

Finder file-target operations additionally require a Python `sqlite3` build
exposing `Connection.serialize` and `Connection.deserialize`; the application
checks these APIs and fails closed before opening a file target. The pinned
Python 3.11.13 environment is the supported reproducible build.

`uv sync --locked` fails instead of changing the lockfile when the project
metadata and `uv.lock` disagree. Copy `.env.example` to `.env` only when a
shell or process manager will load it; the application itself does not parse
`.env` files. The only supported setting is `MEDIA_HOUSE_DB`, which supplies
the default SQLite path when `--db` is omitted. The command-line `--db` value
continues to take precedence because it is parsed by the existing CLI.

## Run locally

The installed `media-house` entry point and the existing module invocation are
equivalent. Examples below use `uv run` so the locked environment is selected:

```bash
uv run media-house --help
uv run media-house --db .media_house/demo.sqlite3 package-list
uv run python -m media_house.cli discover import tests/fixtures/discovery_synthetic.json
```

## Web UI (Phase 4)

[![CI](https://github.com/cozzitsjaiswal/media-house/actions/workflows/ci.yml/badge.svg)](https://github.com/cozzitsjaiswal/media-house/actions/workflows/ci.yml)

The API serves a zero-build-dependency Web UI directly from
`media_house_api/static/` (semantic HTML, plain CSS, and vanilla ES modules).
No Node/npm build step is required in production.

- **Operator Command Center:** `GET /app`
- **Client Portal:** `GET /portal`
- **Static assets:** `GET /assets/...`

Authentication is bearer-token only. The browser keeps the token in
`sessionStorage` (never cookies, localStorage, or URL query parameters) and
clears it on logout or a `401` response. The UI uses `fetch` with
`Authorization: Bearer ...` and renders dynamic data through DOM text APIs
(no `innerHTML` sinks).

The Operator Command Center includes overview KPIs, prospects/discovery,
outreach queue approve/dispatch, pipeline operations, an autonomous jobs
monitor (retry/cancel), and an admin-only area for companies, users, and auth
audit CSV export. The Client Portal is company-scoped and reads/writes only the
portal and support endpoints exposed to client users.

These routes are additive: the existing `GET /` JSON response and all `/api/*`
endpoints keep their previous behavior.

The CLI defaults to `.media_house/media_house.sqlite3` and creates local state
only when a database-backed command is run. Discovery planning, saved-result
preview, and the synthetic finder path remain offline; network access still
requires the explicit `discover run --confirm-network` flag documented below.

For a container rebuild, Docker (or a compatible builder) uses the pinned
Python base image and `uv.lock`:

```bash
docker build -t media-house:local .
docker run --rm media-house:local --help
```

The image stores its default database under `/data`; mount a host directory at
`/data` when a container run needs persistence. No credentials are baked into
the image or read during the build. The build runs the offline test suite
before it produces the runnable image.

## API authentication

The REST API is mounted under `/api`. Accounts are managed by an administrator:

- `POST /api/auth/login` returns a bearer token in the response body. Failures
  are throttled per client address and per account within a 15-minute window:
  5 failed attempts for one email from one client refuse that client for that
  account, and 20 failures from one client IP refuse that address for 15
  minutes. An account is locked for 15 minutes only when failures arrive from
  at least 3 distinct client addresses, so one source cannot deny a known user
  access. A refused attempt receives `429` with a `Retry-After` header, even
  when the password is correct, and a successful sign-in clears both counters.
  An unknown email address still runs a full password-hash verification
  against a throwaway value, so response timing does not reveal whether an
  account exists. The counters are stored in the auth database, so they
  survive a restart and every worker sees the same state. Each attempt writes
  inside a `BEGIN IMMEDIATE` transaction, which serializes concurrent writers,
  so a burst of requests cannot all pass before any failure is recorded. A
  reservation left behind by a worker that dies mid-request stops counting
  after 2 minutes.
- Email addresses have one canonical form: surrounding whitespace is removed
  and the value is lowercased. Registration, sign-in, invitations and user
  lookups all compare that form, so `User@Example.com`, `user@example.com` and
  ` user@example.com ` mean the same account. Registering another casing of an
  existing address answers `409 user_exists`, and sign-in accepts any casing.
  Databases from older builds are normalized on first open; if two accounts
  already differ only by case, startup fails with both row ids instead of
  merging them.
- Behind a reverse proxy, set `MEDIA_HOUSE_TRUSTED_PROXIES` to the proxy
  addresses or networks (comma-separated, e.g. `10.0.0.0/8`).
  `X-Forwarded-For` is honoured only from those peers, and the rightmost
  untrusted hop becomes the client key, so one visitor cannot lock out everyone
  else behind the proxy. When the variable is unset the header is ignored and
  the TCP peer is the key; behind a proxy that means all visitors share one IP
  bucket, so configure it before exposing the API.
- `POST /api/auth/register` (admin only) creates accounts, and only a
  company-less (install-wide) administrator may do so. A company-scoped
  administrator gets `403 insufficient_role` for every attempt, before any
  address is looked up, so registration cannot be used to probe whether an
  address exists in any tenant. `GET /api/auth/users` is admin-only: a scoped
  administrator sees only its own company's accounts, while company-less
  accounts and other tenants' users are never included; only the install-wide
  administrator sees every account.
- `POST /api/auth/users/{id}/deactivate` and `.../reactivate` (admin only)
  disable and restore sign-in; deactivation also deletes every session the
  account holds. A deactivated account fails sign-in with the same `401
  invalid_credentials` as a wrong password. `PATCH /api/auth/users/{id}/role`
  sets `admin`, `operator` or `viewer`, taking effect on the next request
  because the role is read from the account row. All three are company-scoped
  (`404 user_not_found` for other tenants, matching unknown ids), audited as
  `user_deactivated`, `user_reactivated` and `user_role_changed`, and refuse
  changes to the caller's own account (`400 cannot_modify_self`). A scoped
  administrator may not grant the `admin` role (`403 insufficient_role`). A
  company cannot lose its last active administrator: demoting or deactivating
  that account returns `409 last_admin` and writes no audit row. The count is
  per company, so one tenant's administrators never satisfy another's, and the
  company-less install scope is guarded the same way.
- `POST /api/auth/users/{id}/unlock-login` (admin only) clears the sign-in
  throttle counters for one account, including every per-source counter, and
  returns `{"email", "was_throttled"}`. The flag is true only when an attempt
  would actually have been refused — an active account lockout, or a source
  that spent its quota — not merely because counters existed; the same value is
  recorded as `login_lockout_cleared` with `was_throttled`. The per-IP throttle
  is not touched, so unlocking an account does not unthrottle the address that
  was attacking it. Like the other account endpoints it is company-scoped
  (`404 user_not_found` for other tenants) and idempotent. Reactivation and
  `unlock-login` are fail closed as well: their `auth_audit` / throttle-audit
  row commits with the security-state change, so a failed audit insert undoes
  it.
- `POST /api/auth/invitations` (admin only) creates a pending invitation for an
  `operator` or `viewer`; a scoped admin may only invite into its own company.
  The response is always `202 {"status": "invited"}` with no user lookup and no
  token, so it never reveals whether the address exists. `GET
  /api/auth/invitations` lists invitations with the same company scoping.
- Manual delivery: `POST /api/auth/invitations/{id}/link` (install-wide
  administrator only) mints a fresh 7-day token and invalidates any previous
  one. A scoped admin cannot read a link, so it cannot redeem an invitation to
  probe an address.
- Re-inviting an address in the same company refreshes its single pending
  invitation instead of adding another: the name, role and expiry are replaced
  and any previously minted link stops working. Addresses are compared
  case-insensitively, so `Hire@Local` and `hire@local` are the same pending
  invitation, and stored invitation addresses are canonical lowercase. An older
  auth database is normalized on first open: the newest pending invitation per
  company and address is kept and the rest are revoked with their links
  cleared.
- `DELETE /api/auth/invitations/{id}` (admin only) revokes a pending invitation
  in the caller's company, invalidating its link immediately. An accepted,
  already-revoked or other-tenant invitation is a `404`.
- A bearer token is also refused after 30 minutes without an authenticated
  request, even if its 7-day expiry has not arrived. Activity refreshes this
  idle window, and an idle session is deleted on refusal or startup sweep
  rather than left in the listing or allowed to become valid again. The admin
  and self-service listings hide idle sessions and their ids answer `404` to
  revocation, matching authentication. Existing auth files receive the tracking
  column on first open, backfilled from the session's creation time. Activity
  touches the column at most once a minute, so a stream of GET requests does
  not write to the auth database on every call. All auth-database writes, the
  touch included, are serialized by an in-process reentrant lock.
- `POST /api/auth/invitations/accept` (public) takes `{"token", "password"}`
  in the JSON body; the token is never carried in a URL path. It sets the password and
  creates the account with the role and company stored on the invitation. The
  token is single-use; invalid, used, expired and already-registered addresses
  all return the same `400 invalid_invitation`.
- `POST /api/auth/reset-password` (admin only) changes a password, revokes the
  target's sessions, clears any pending reset link, and answers `404` for targets outside the caller's company
  using the same body as an unknown address, so an administrator cannot probe
  another tenant's email address.
- `GET /api/auth/sessions` (admin only) lists live sessions: id, `user_id`,
  `user_email`, `company_id`, `created_at`, `expires_at`, `ip` and `user_agent`.
  A company-scoped administrator sees only sessions belonging to accounts in its
  own company; the install-wide administrator sees all of them. `ip` and
  `user_agent` are recorded when the session is created at sign-in: the client
  address resolved through `MEDIA_HOUSE_TRUSTED_PROXIES` (the same value the
  sign-in throttle uses) and the request's `User-Agent` header. Expired rows are
  excluded, and the bearer-token digest stored in `sessions.token` is never
  selected or returned. A scoped administrator's listing therefore cannot
  enumerate another tenant's sessions.
- `POST /api/auth/password-change` (any authenticated caller) rotates the
  caller's own password after confirming `current_password`; a wrong current
  password is `400 invalid_current_password`, and the new password follows the
  same policy as every other password write. Wrong guesses advance the same
  email-keyed counter as sign-in and are answered `429 too_many_attempts` with
  `Retry-After` once locked — checked before the password, and cleared by a
  successful change — so a stolen token cannot be used to guess the password.
  The hash update and the deletion
  of the caller's other sessions commit together, so tokens issued before the
  change stop working while the session that made the call stays signed in. The
  change writes `password_changed_self` and reports it with
  `X-Audit-Recorded`.
- `POST /api/auth/sessions/{id}/revoke` (admin only) revokes one session with
  `204`. The session is looked up through its account's company, so a session
  outside the caller's company answers `404 session_not_found` exactly like an
  unknown id; a scoped administrator can neither probe nor cut off another
  tenant. An expired session answers the same way, since there is nothing
  left to revoke. A successful revocation writes `session_revoked` and reports
  it with `X-Audit-Recorded`.
- `POST /api/auth/users/{id}/sessions/revoke` (admin only) revokes every live
  session of one account without changing its password or deactivating it, the
  surgical response to a suspected token leak; the account stays usable and a
  new sign-in works immediately. Only sessions that are still usable are
  deleted and counted, so an expired or idle row is not reported as revoked;
  the startup sweep removes it. It uses the same company-scoped target lookup
  as the other account-management routes (`404 user_not_found` for other
  tenants, identical to an unknown id) and returns `{"revoked": <count>}`. The
  change writes `sessions_revoked` and reports it with `X-Audit-Recorded`.
- `GET /api/auth/sessions/me` (any authenticated caller) is the self-service
  listing: only the caller's own live sessions, with the same fields, expiry
  and idle filters as the admin listing and never the token digest.
- `POST /api/auth/sessions/me/{id}/revoke` (any authenticated caller) deletes one
  of the caller's own sessions and answers `204`; another account's session id
  answers `404 session_not_found` exactly like an unknown id. The change writes
  `session_revoked_self` and reports it with `X-Audit-Recorded`.
- `DELETE /api/auth/revoke` (any authenticated caller) is the bulk self-service
  counterpart: it deletes all of the caller's sessions at once and answers
  `204`, or `401 missing_or_invalid_token` when the caller holds no live
  session.
- Session tokens are stored as SHA-256 digests in `sessions.token`; the raw
  bearer token is returned once at sign-in and never persisted. Databases from
  older builds have their existing tokens hashed in place on first open, guarded
  by `PRAGMA user_version` so a digest can never be hashed twice.
- Expired rows are garbage-collected when the auth database is opened: sessions,
  invitations and password-reset requests past `expires_at` are deleted. Live
  rows are kept, and audit events are untouched.
- Manual password reset: `POST /api/auth/users/{id}/password-reset` (admin only)
  opens a request for a user in the caller's company and answers `202 {"status":
  "reset_requested", "reset_id": <id>}`. The id is not a credential — only an
  install-wide administrator can mint a link from it — and no token is returned.
  `POST
  /api/auth/password-resets/{id}/link` (install-wide administrator only) mints a
  single-use 24-hour token, rotating any previous one; `POST
  /api/auth/password-resets/accept` (public) takes `{"token", "password"}` in
  the JSON body and sets the new password, revoking every session for that user
  in the same transaction. Invalid, used and   expired links share one `400 invalid_reset` response.
- Every `/api/auth` response carries `Cache-Control: no-store` and `Pragma:
  no-cache`, so tokens, account lists and session listings are never retained
  by a shared cache.
- `GET /api/auth/audit` (admin only) reads the append-only auth ledger. It
  accepts `action`, `occurred_from`, `occurred_to`, `after`, `limit` and
  `format=json|csv`; JSON returns `{items, next_cursor, has_more}`, CSV returns
  one bounded page with `X-Next-Cursor`/`X-Has-More`. A scoped admin sees only
  rows tagged with its own `company_id` (an indexed column backfilled from
  legacy metadata on open); install-scope rows remain private to the
  install-wide administrator. `auth_audit` and `throttle_audit` reject
  `UPDATE` with a trigger but allow `DELETE` only through the explicit
  `prune_audit(before=...)` retention helpers, so an operator can bound growth
  without editing history.
- `GET /api/admin/readiness` (admin only) answers `200 {"ready": true}` while
  the install can do its work and `503 {"ready": false}` when a database
  refuses writes, so a probe can gate traffic on it rather than on the process
  merely being up. All three databases are probed, each reported in the same
  shape as `checks.database`, `checks.auth_database` and `checks.jobs_database`
  with `writable`, `contended`, the configured `path`, and the SQLite `error`
  when it is not writable. The identity and queue files are included because a
  read-only `auth.sqlite3` still serves reads while nobody can sign in, and a
  queue that cannot be written stops dispatching and background work. `ready`
  covers the CRM and identity files only; a queue fault is reported in
  `checks.jobs_database` but does not `503`, because signing in and working the
  CRM still succeed and refusing every request would break more than the fault
  itself. `checks.backup` reports `snapshot` (the newest snapshot directory),
  `age_seconds`, the watched `backups_dir`, and — against `max_age_seconds`,
  set by `MEDIA_HOUSE_BACKUP_MAX_AGE_HOURS` (default 48) — a `stale` flag. A
  missing snapshot is `stale: true` with a `null` age, because the only backup
  you can restore is one that exists. Only a directory holding a
  `manifest.json` counts, so a CRM-only copy or a half-written dot-prefixed
  staging directory is not mistaken for one. Like the queue it is reported and
  does not `503` — alert on `stale`, since a stale backup says nothing about
  serving requests. A
  database another
  writer is holding the lock on is still ready: `SQLITE_BUSY` means "retry",
  not "broken", and answering `503` there would pull a healthy, merely busy
  instance out of rotation as traffic peaks. The probe reports
  `checks.database.contended` with the lock message in `note`, so the state
  stays visible without being fatal; a read-only file or a full disk is still
  `503`. The probe runs on its own short-lived connection opened with no busy
  timeout, so a lock is answered immediately rather than after the request
  connection's five-second timeout, and a transaction already open elsewhere
  cannot make a healthy install look broken. It also reports
  `checks.job_queue`: `queued`, `running`, `backlog` (`queued + running`),
  `oldest_queued_age_seconds` over `queued` rows and `dead_letter`. A queued row
  is one an idle worker could claim now, so a job parked by retry backoff is
  still `queued`; the age is `null` on an empty queue and is never clamped, so
  a clock skew shows up as a negative age instead of a healthy zero. The
  database check is a real write: it opens a transaction, creates a table and
  rolls it back, because `BEGIN IMMEDIATE` alone succeeds against a database
  whose directory will not accept the rollback journal. That is why a writable
  file in a read-only directory is reported as not ready. `GET /api/health`
  stays the unauthenticated liveness check with no database or queue detail.
- Every response carries an `X-Request-ID` header, and every log line written
  while serving that request is prefixed `[request_id=<id>]`, so a failure a
  user reports can be matched to its log entries. A request that supplies a
  plausible `X-Request-ID` (8-128 characters of `A-Za-z0-9._:-`) has it echoed
  and logged; anything else is replaced with a generated 32-character id, so a
  caller cannot inject control characters or unbounded text into the logs. The
  id is also returned in the `request_id` field of an unexpected-error body,
  and the id is cleared between requests so background work cannot inherit it.
- `GET /api/auth/users`, `/api/auth/invitations`, `/api/auth/sessions`,
  `/api/auth/sessions/me` and `/api/audit-events` accept `limit` (default 100,
  max 500) and `after` (an id cursor). The default response remains a flat
  array; `paginated=true` returns `{items, next_cursor, has_more}`. Invitations
  are ordered newest-first, all other listings oldest-first. Supporting indexes
  cover tenant scopes and `(object_type, object_id)` lookups.

- Operators can queue durable autonomous jobs in a separate SQLite queue
  (`MEDIA_HOUSE_JOBS_DB`, default `.media_house/jobs.sqlite3`) with
  `POST /api/jobs`; `GET /api/jobs` uses the same `limit`/`after` cursor as other
  listings, and `GET /api/jobs/{id}`, `retry` and `cancel` are tenant-scoped with
  identical 404s for unknown/foreign ids. The queue claims jobs atomically,
  requeues failures with exponential backoff, dead-letters after `max_attempts`,
  and recovers stale locks from crashed workers. Run a worker with
  `.venv/bin/python -m media_house_api.cli worker --once` (or continuously
  without `--once`, with SIGINT/SIGTERM graceful shutdown).
- The three real handlers stay inside existing safety gates:
  `discover_leads` runs bounded discovery (one authorized Overpass POST or a
  saved result), then reuses the existing normalization, scoring, dedupe and
  prospect import; `prepare_outreach_drafts` creates drafts only for eligible
  verified/scored prospects without an existing draft, always
  `PENDING_APPROVAL` with no send; `prune_audit_logs` calls the existing retention
  helpers with a validated cutoff. No external queue service is required.
- Approved drafts can be dispatched by operators/admins with
  `POST /api/outreach-drafts/{id}/dispatch`. That endpoint only queues a
  `send_approved_outreach` job; the worker resolves a pluggable delivery adapter
  and re-checks approval, permission, opt-out state and a real destination
  immediately before any send. `MEDIA_HOUSE_OUTREACH_MODE` defaults to
  `dry_run` (or unset), which records `dry_run` deliveries without network
  calls. `live` email uses `smtplib` with `MEDIA_HOUSE_SMTP_*`; WhatsApp/voice
  use a signed JSON POST to `MEDIA_HOUSE_OUTREACH_WEBHOOK_URL`. A partially or
  fully handled draft is never sent twice. Pre-send safety checks record a
  `blocked` delivery and return `send_performed: false`; adapter
  misconfiguration is recorded as `failed` and raised as a retryable job
  error. Delivery attempts are stored in the `outreach_deliveries` table.
- Inbound webhooks `POST /api/webhooks/outreach` and
  `POST /api/webhooks/payments` require an HMAC-SHA256 signature of the raw
  body in `X-Media-House-Signature` / `X-Media-House-Payment-Signature` using
  `MEDIA_HOUSE_WEBHOOK_SECRET` / `MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET`; both fail
  closed with 503 when their secret is unset. `opt_out` marks the prospect,
  cancels pending send jobs and records one audit event per `event_id`.
  `bounce` and `reply` update the delivery and prospect once. Payments verify
  the invoice's currency and amount before marking it PAID, and replayed
  events or a second UTR cannot double-credit.

- Every path that sets a password — registration, invitation acceptance, reset
  link redemption, the self-service change and the direct admin reset — requires
  8 to 128 characters and
  at least one non-whitespace character, answering `400 invalid_password`
  otherwise. Whitespace around real characters is allowed. Sign-in is exempt,
  so accounts that predate the policy can still authenticate and change their
  password.

Credential changes and credential use are written to `audit_events`:
successful registrations record `user_created`, direct resets record
`password_reset`, a self-service change records `password_changed_self`,
link-based resets record `password_reset_requested`,
`password_reset_link_issued` and `password_reset_completed`, and session
revocation records `session_revoked` or `sessions_revoked`, with the acting
administrator in `actor` and target identifiers in `metadata`. Sign-in records
`login_succeeded` (the account in `actor`, plus `ip` and `user_agent`), every
rejected sign-in — unknown address, wrong password or deactivated account —
records `login_failed` (actor `unauthenticated`, with the
submitted address and client address in `metadata`), the attempt that crosses
the account lockout threshold additionally records `login_locked_out`, an
administrator clearing one records `login_lockout_cleared`, and
`DELETE /api/auth/revoke` records `logout_succeeded`, and a user revoking one
of their own sessions records `session_revoked_self` with that user as both
actor and target. No row ever contains a
password, bearer token or token digest. An attempt refused while a lockout is
already active is refused before the password check and is not audited again,
so the unauthenticated endpoint cannot grow the table without bound.
Security-critical changes — account creation, invitation acceptance, role
changes, deactivations, direct resets, self-service password changes, completed
link resets, session revocations and logout — are audited fail-closed. The change first writes an `auth_audit` row in
the auth database, inside the same transaction as the change itself, so an audit
write that fails rolls the change back and the caller gets a `500` with the
previous state intact. (A no-op, such as revoking no live sessions, changes
nothing and writes no row.) The row also mirrors into the CRM `audit_events`
feed; that copy lives in a different SQLite file, is written after the commit
and remains best-effort, which the `2xx` response reports with
`X-Audit-Recorded: true|false` — a `false` value is also logged at ERROR.

## Safety boundary

- CSV rows are validated before any database write; a file with an invalid row
  is rejected atomically.
- A company is deduplicated by normalized website domain when one is supplied,
  otherwise by normalized company name plus region. Each distinct accepted row
  adds source evidence with URL, observed timestamp and researcher.
  Discovery additionally reuses the stable OSM object URL already in source
  evidence, even when the object name, website or query geography label changes.
  Conflicting source/domain identities reject the entire import for review.
- Unknown contact, permission and opt-out values remain explicit. An existing
  opt-out is sticky and cannot be cleared by a later import.
- Fit scores are deterministic and explainable. They are an initial heuristic,
  not a market-validated probability or a claim that a prospect has a need.
- Outreach drafts stay `PENDING_APPROVAL`. Approval requires a supplied human
  actor and a `granted` or `not_required_confirmed` channel permission. An
  approved draft still does not call a provider; its audit metadata explicitly
  records `send_performed: false`.
- Completed customer meetings can be recorded with human-authored notes and an
  explicit recording policy. The local app stores no audio or calendar data;
  early lead states advance to `discovery_complete`, while later proposal or
  delivery states are preserved.

Only `discover run --confirm-network` can request data from an Overpass
endpoint. Planning, saved-result preview, cache-only reuse and importing are
offline. Discovery never creates/approves outreach drafts or sends email,
WhatsApp, calls, or any other messages. It does not fetch discovered websites.
There are no paid services, credentials, scheduled requests or background jobs.

## CLI

Run from the workspace root:

```bash
python3 -m media_house.cli --help
# Use a populated CSV that follows the supplied template header.
python3 -m media_house.cli --db .media_house/demo.sqlite3 import-csv \
  path/to/populated-leads.csv \
  --researcher "founder"
# Inspect the JSON list and use a returned prospect id.
python3 -m media_house.cli --db .media_house/demo.sqlite3 list
python3 -m media_house.cli --db .media_house/demo.sqlite3 draft 1 \
  --actor "founder" --channel email --content "Human-reviewed draft text"
python3 -m media_house.cli --db .media_house/demo.sqlite3 approve-draft 1 \
  --actor "founder"
python3 -m media_house.cli --db .media_house/demo.sqlite3 meeting-record \
  --prospect-id 1 --meeting-at "2026-10-20T10:00:00+05:30" \
  --notes-permission permission_granted \
  --recording-policy not_recorded --actor "founder" \
  --notes "Human-authored meeting notes"
python3 -m media_house.cli --db .media_house/demo.sqlite3 meeting-list \
  --prospect-id 1
# The requirements capture/approval/export workflow is shown below.
python3 -m media_house.cli --db .media_house/demo.sqlite3 export-csv export.csv
```

### Backups and restores

An install is three databases, not one: the CRM store, the identity store
(users and sessions) and the durable job queue. A snapshot that covers only the
CRM file restores into an install nobody can sign in to and whose queued work
has vanished, so `backup` now snapshots all three by default:

```bash
# Snapshot every database (refuses to write onto a live file).
uv run media-house --db .media_house/media_house.sqlite3 backup \
  backups/install-$(date +%Y%m%dT%H%M%SZ)

# Restore into a NEW directory; an existing file is never overwritten.
uv run media-house restore backups/install-20261204T101500Z \
  .media_house/restored
```

The destination is a directory holding `crm.sqlite3`, `auth.sqlite3` and
`jobs.sqlite3`; the snapshot keeps the `manifest.json` that records which
components were captured, and the restored files are renamed to their canonical
names on the way out. Every file is copied with the SQLite online backup API, so each one
is a consistent point-in-time copy even while its database is being written;
the three are not one atomic instant, so a job committed mid-backup can appear
in the queue copy but not the CRM copy. `--auth-db` and `--jobs-db` (defaults
`MEDIA_HOUSE_AUTH_DB`, or `.media_house/auth.sqlite3`, and
`.media_house/jobs.sqlite3`) say where to find them. A missing or empty CRM or
auth database fails the backup closed — a snapshot that silently omits
identities looks restorable but is not — while the queue is optional, so a
fresh install with no queue file still backs up. The files are staged and moved
into place only once every component is copied, so a failure leaves no
half-written snapshot. Every file in the snapshot, including the manifest, is
written `0600` inside a `0700` directory: it holds password hashes and live
session rows, so it must not be world-readable.

`--scope crm` keeps the old single-file copy for moving CRM data alone:

```bash
uv run media-house --db .media_house/media_house.sqlite3 backup \
  --scope crm backups/media_house.sqlite3
```

`backup` prints the snapshot path and the table list, and refuses to write onto
the database it is copying. `restore` auto-detects the two formats, writes every
restored file `0600` like the snapshot it came from, and verifies each one with
`PRAGMA integrity_check` before reporting success,
exiting `2` on a missing snapshot, an incomplete snapshot, or an existing
destination. A restore creates new files and does not touch the running
install: point `MEDIA_HOUSE_DB`, `MEDIA_HOUSE_AUTH_DB` and
`MEDIA_HOUSE_JOBS_DB` at the restored directory and restart to promote it.

### Running the API and job worker under systemd

`deploy/systemd/` holds the units for every long-running piece: the API, the
job worker, and the nightly backup. Copy them once, then reload:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/*.service deploy/systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now media-house-api.service media-house-job-worker.service
systemctl --user enable --now media-house-backup.timer
# User units stop when the last session ends unless lingering is enabled.
loginctl enable-linger "$USER"
```

None of the units contain a credential. The API and worker read
`~/.media_house/media-house.env`, which is gitignored, must be `0600`, and is
the only place the bootstrap admin password, SMTP credentials and webhook
secrets belong:

```bash
install -m 600 /dev/null .media_house/media-house.env
# Then add lines such as:
#   MEDIA_HOUSE_ADMIN_PASSWORD=...
#   MEDIA_HOUSE_SECRET_KEY=...
#   MEDIA_HOUSE_SMTP_PASSWORD=...
```

A unit file is world-readable, so a secret written into `Environment=` in a unit
is readable by every account on the host — that is why the units use
`EnvironmentFile=` and pin nothing else. Keep per-install overrides in
`systemctl --user edit <unit>` rather than editing the tracked copy.

Both services start through the production entry points: the API runs
`create_app_for_prod` and the worker runs `worker --production`, which applies
the same validation. Startup fails closed when the environment would be unsafe,
so the file must contain a real `MEDIA_HOUSE_SECRET_KEY` (not the development
default), an explicit `MEDIA_HOUSE_CORS_ORIGINS` allowlist (never `*`),
`MEDIA_HOUSE_ADMIN_PASSWORD`, and both `MEDIA_HOUSE_WEBHOOK_SECRET` and
`MEDIA_HOUSE_PAYMENT_WEBHOOK_SECRET`. Every other setting is optional and
defaults to the same value the development path uses.

The live databases are `0600` as well, not just their snapshots. Each store
creates its own file owner-only before opening it and tightens an existing file
on open, so an install created under a permissive umask, or by an older version,
is fixed the next time the API or CLI touches it. SQLite creates a new
`-journal`, `-wal` or `-shm` file beside a database with that database's mode,
so those are private too; a sidecar left behind by a crash keeps its old mode,
which is why the store also tightens any existing sidecars when it opens the
file. This is a POSIX permission: on a filesystem without Unix modes (FAT,
some network mounts) it is a no-op, and a snapshot copied onto one carries no
protection.

The same operations are available to an install-wide administrator over HTTP
(`POST /api/admin/backup`, `POST /api/admin/restore`), which default to the same
install scope; pass `"scope": "crm"` for the single-file CRM copy. A
company-scoped administrator is refused, because a snapshot contains every
tenant's rows and every account. The API validates a restore but never repoints
the running application.

Those endpoints never touch arbitrary paths. A request names a file inside
`MEDIA_HOUSE_BACKUPS_DIR` (default `.media_house/backups`); a relative name is
anchored there, and any value that resolves outside it — a `..` traversal, an
absolute path elsewhere, or a symlink pointing out — is refused with
`400 path_outside_backups_dir`. The directory is created on first backup.

`uv run --group dev python scripts/restore_drill.py` runs the full drill
(snapshot → restore → `integrity_check` per file → boot the app on the restored
databases and sign in with an account that exists only in the restored auth
file); CI runs it on every push so the recovery path cannot rot silently.

The header-only supplied template is useful as a schema reference; an import
row must contain the required values, and must use explicit `unknown` markers
where contact, permission, or opt-out information is unresolved.
Meeting recording policies are `not_recorded`, `permission_granted`, or
`permission_denied`; the field records operator metadata only and does not
enable recording or contact a provider. Notes require either
`permission_granted` or `not_required_confirmed` metadata.

## Requirements capture and approval

Requirements JSON must follow the retained source-of-truth files
[`CLIENT_REQUIREMENTS_TEMPLATE.md`](media_house_complete_documentation/media_house_starter/docs/CLIENT_REQUIREMENTS_TEMPLATE.md)
and
[`client_requirements.schema.json`](media_house_complete_documentation/media_house_starter/schemas/client_requirements.schema.json).
Capture is allowed only for an existing completed meeting. The local store
adds the linked `meeting_id` and `prospect_id`, assigns the next document
version, preserves the source/status label on every requirement, and records a
content hash.

The supported requirement status labels are exactly
`CLIENT_STATED`, `OBSERVED`, `PROPOSED`, `ASSUMPTION`, `OPEN_QUESTION`,
`APPROVED`, and `OUT_OF_SCOPE`. The document lifecycle is:

- `DRAFT`: captured working notes; exportable, but not approved.
- `NEEDS_CLARIFICATION`: unresolved information prevents review.
- `READY_FOR_REVIEW`: complete enough for a human approval decision; it is
  still not approved.
- `APPROVED`: created only by `requirements-approve` with a human actor,
  timestamp and matching version hash. Every requirement must already be
  explicitly `APPROVED` or `OUT_OF_SCOPE`; no other label is promoted silently.
- `SUPERSEDED`: an older approved baseline retained for history after an
  explicitly linked newer version is approved.

An approved baseline cannot be edited in place. Capture a new version with
`--supersedes-id` and approve that version explicitly. No requirements command
sends messages, invokes a calendar, records/transcribes meetings, creates a
proposal, verifies payment, or deploys software.

A prospect with any requirements history cannot be deleted, preserving draft,
approved, and superseded records for history.

### Capture and approve an initial baseline

Start with a recorded meeting that has no approved requirements baseline. Set
`MEETING_ID` to its actual returned meeting ID. First prepare and human-review
`requirements-ready.json` for that meeting's client, using the schema above:

- Set the document's `status` to `READY_FOR_REVIEW`.
- Every requirement must already be explicitly `APPROVED` or `OUT_OF_SCOPE`;
  do not relabel unreviewed statements merely to pass the approval gate.
- Leave approval metadata absent/null. Omit `document_version` for allocation,
  or supply the next version for this meeting.

Run from the repository root with the existing locked environment. The commands
extract the actual document ID from capture's JSON response; a document ID is
not necessarily the meeting ID. The `&&` chain stops if any step fails.

```bash
MEETING_ID=1  # Replace with the actual ID returned by meeting-record.
CAPTURED_REQUIREMENTS="$(
  uv run --locked --no-sync media-house --db .media_house/demo.sqlite3 \
    requirements-capture "$MEETING_ID" requirements-ready.json \
    --actor "founder" --status READY_FOR_REVIEW
)" &&
DOCUMENT_ID="$(
  uv run --locked --no-sync python -c \
    'import json, sys; print(json.load(sys.stdin)["id"])' <<< "$CAPTURED_REQUIREMENTS"
)" &&
uv run --locked --no-sync media-house --db .media_house/demo.sqlite3 \
  requirements-list --meeting-id "$MEETING_ID" &&
uv run --locked --no-sync media-house --db .media_house/demo.sqlite3 \
  requirements-approve "$DOCUMENT_ID" --actor "founder" &&
uv run --locked --no-sync media-house --db .media_house/demo.sqlite3 \
  requirements-export "$DOCUMENT_ID" requirements-export.json --actor "reviewer"
```

Capture produces an unapproved `READY_FOR_REVIEW` record; only the separate
approval command approves it. This example exports that approved version with
the actual exporter actor. For an existing approved baseline, use the explicit
superseding-version flow described above instead.

### Requirements export: exporter identity and delivery ordering

Export now requires the actual human exporter, not the document creator. Here
`DOCUMENT_ID` is the ID extracted above (or an actual ID selected from
`requirements-list`), not a hard-coded example ID:

```bash
uv run media-house --db .media_house/demo.sqlite3 requirements-export \
  "$DOCUMENT_ID" requirements-export.json --actor "reviewer"
# JSON only on stdout; audit uses the explicitly supplied exporter:
uv run media-house --db .media_house/demo.sqlite3 requirements-export \
  "$DOCUMENT_ID" - --actor "reviewer"
```

The store API intentionally now requires the keyword-only argument
`store.export_requirements(document_id, destination, actor="reviewer")`.
Callers must supply it; no identity is inferred from `created_by`. The existing
human-actor rules reject empty/unknown/machine actors. Identity remains a local
operator attestation, not authentication. Return content and JSON formatting are
unchanged. CLI positional arguments are unchanged; omitting `--actor` exits 2.

File exports use this order:

1. Validate the exporter and stored document integrity; serialize and UTF-8
   encode completely before creating any output directories or files.
2. Create missing parent directories, then an exclusive temporary file in the
   destination directory. Write the complete payload, flush, fsync and close it.
3. Insert and **commit** `requirements_exported` with the actual exporter as
   `actor`, document creator separately as `metadata.created_by`, and metadata
   `destination_type: "file"`, `delivery_order: "audit_before_delivery"`,
   `delivery_confirmed: false`.
4. Only after audit commit, replace the destination with the staged file.
   Remove only this operation's owned temporary file on handled failures.

**SQLite and filesystem delivery are not jointly atomic.** Audit-insert/commit
failure rolls back the DB transaction, removes the staged file and leaves an
existing destination unchanged (an absent destination stays absent). Write,
flush, fsync and close failures occur before audit commit and retain the old
destination. Permission failures are reported rather than bypassed.

If replacement fails **after** audit commit, the audit remains and does not prove
delivery. The CLI returns 2 with `audit committed but delivery failed/unconfirmed`
and no success summary; the staged file is removed. The event name is retained
for compatibility but means an audited export attempt, not a delivery receipt.
Even successful attempts retain `delivery_confirmed: false`; inspect the return
status and actual output file rather than treating that field as a success flag.

For stdout/caller-owned streams, validation and serialization also precede audit
commit, then write/flush occurs without closing the caller's stream. Audit
failure emits no document bytes. Post-commit stream errors may leave partial
output and a committed audit; emitted bytes cannot be retracted.
Shell redirection or opening a caller-owned file stream can itself truncate a
file before the app runs; use the CLI file output argument/store path destination
for the file-preservation guarantee, not `> existing-file.json`.

Residual limits: abrupt termination can leave a staging file, an audited but
undelivered document, or delivery whose success the caller did not observe.
The parent directory is not fsynced, so rename durability across power loss is
not guaranteed. New empty parent directories may remain after failure. If the
filesystem refuses staging-file removal, the error reports its exact owned
path for manual recovery; cleanup cannot be guaranteed against permission or
filesystem failure. No broad deletion or automatic retry is performed.

Replacement files use the temporary file's restrictive permissions (normally
`0600` on Linux), rather than preserving the old destination's permissions.
Replacing a destination symlink replaces the link, not its target. The active
SQLite main database and its `-wal`, `-shm`, and `-journal` companion paths,
including resolved aliases, are rejected before output-directory creation,
staging, or audit writes. The guard uses the open connection's filename and
resolved main path, retaining SQLite's symlink spelling for companion names;
changing the working directory does not change which database is protected.
This is a narrow safety guard, not protection for caller-opened streams or
comprehensive hostile-path/race protection.

## Checks

```bash
uv lock --check
uv run python -m unittest discover -s tests -v
uv run python -m compileall -q media_house tests
# An entirely synthetic saved-result preview, with no database/network access:
uv run python -m media_house.cli discover import tests/fixtures/discovery_synthetic.json

# Full pytest suite (install the dev group first: uv sync --group dev)
uv run --group dev python -m pytest tests -q

# End-to-end browser audit. It boots its own API against throwaway databases,
# drives Chromium through /app and /portal, prints one PASS/FAIL per assertion
# and exits non-zero on failure. Needs a browser once:
#   uv run --group dev playwright install chromium
uv run --group dev python scripts/browser_audit.py
```

The discovery tests use synthetic JSON and injected HTTP openers. An explicit
guard rejects accidental real urllib requests. No live-source availability,
coverage, data quality or endpoint compatibility has been verified by these
checks.
Both files in `tests/fixtures/` are fabricated offline examples, including their
source IDs/timestamps; they do not report records retrieved from OpenStreetMap.

## Optional local agent tooling

The project-scoped OmniRush/OpenCode state and the separately managed Agency
Agents checkout are excluded from version control. They are not required to
set up, run, test, or containerize Media House. The retained
[`docs/AGENCY_AGENTS_GUIDE.md`](docs/AGENCY_AGENTS_GUIDE.md) records their
local safety boundaries for a workspace where those optional tools are present.

## Lead discovery: plan → fetch for review → approve import

The operator supplies a **bbox in south,west,north,east order**, a geography
label, and one or more category filters. Repeated filters are combined with OR;
`shop=*` means the shop tag is present. Values are quoted as literal QL strings,
not interpreted as regular expressions or query fragments. Geography is query
configuration, not a verified business address.

### 1. Inspect the plan (offline)

This **Nagpur pilot bbox is an example configuration only**, roughly a small
central-city study area, not an administrative boundary or a business-logic
default. Choose a suitable small area and category before any request:

```bash
python3 -m media_house.cli discover plan \
  --bbox '21.10,79.02,21.20,79.15' \
  --geography 'Nagpur pilot, Maharashtra, India' \
  --filter 'amenity=restaurant' --filter 'shop=*' \
  --max-results 25
```

The JSON plan shows the endpoint, geography, bbox, filters, query, request cap,
SHA-256 cache key, attribution and license. It makes no HTTP request, creates no
cache directory, and does not initialize SQLite. For negative coordinates use
the equals form, e.g. `--bbox='-1.1,-2.1,-1.0,-2.0'`.

### 2. Explicitly permit a source request and save a review file

**The following command permits network access when the operator runs it.**
Omitting `--confirm-network` prints the plan and exits with code 2, even if a
cache might exist. `--cache-only` is the separate offline path.

```bash
python3 -m media_house.cli discover run \
  --bbox '21.10,79.02,21.20,79.15' \
  --geography 'Nagpur pilot, Maharashtra, India' \
  --filter 'amenity=restaurant' --filter 'shop=*' \
  --max-results 25 --timeout 25 \
  --cache-dir .media_house/discovery-cache --cache-ttl 86400 \
  --confirm-network --output .media_house/nagpur-review.json
```

A successful run writes a versioned, reviewable JSON file atomically and prints
counts plus up to five preview records. It does **not** import anything. The
default `--output -` writes the full result to stdout and the short preview to
stderr, so stdout can be redirected to a file. On failure, the exit code is
nonzero, no successful result is printed, and an existing output file is retained.

For a separately triggered, one-request live smoke test, use one narrow filter
and the smallest result cap first. This is the point at which the operator
chooses to permit network access; it is not run by the test suite:

```bash
python3 -m media_house.cli discover run \
  --bbox '21.16,79.08,21.18,79.10' \
  --geography 'Nagpur smoke-test area, Maharashtra, India' \
  --filter 'amenity=restaurant' --max-results 5 --timeout 15 \
  --cache-dir .media_house/discovery-cache \
  --confirm-network --output .media_house/nagpur-smoke-review.json
```

Review the returned `counts`, `preview`, source timestamp, attribution, and
skipped reasons before using the larger example above. A successful smoke run
still only creates a local review JSON file; it does not write SQLite or send
outreach. If the source request fails, inspect the typed error and follow the
manual recovery steps below rather than repeatedly retrying.

The adapter sends one form-encoded HTTP POST (`data=<urlencoded Overpass QL>`)
with an identifying `MediaHouse-LeadDiscovery/1.0` User-Agent. It requests `nwr`
(nodes, ways and relations) with tags and center coordinates, a server timeout,
a 32 MiB server memory budget, and an `out ... N` output cap. It also applies
the result cap locally and limits the response/file size to 8 MiB. Redirects
are reported rather than followed; no retries or pagination run automatically.
`--endpoint` overrides the default `https://overpass-api.de/api/interpreter`
(for example, an operator's local synthetic test endpoint).

### 3. Review offline; approve only the selected records

```bash
# Full converted-row preview: no SQLite connection and no network access.
python3 -m media_house.cli discover import .media_house/nagpur-review.json

# After review, approve the full file for the existing CSV import pipeline.
python3 -m media_house.cli --db .media_house/pilot.sqlite3 discover import \
  .media_house/nagpur-review.json --confirm-import --researcher 'founder'

# Or preview/import a subset; replace the sample id with one actually returned.
python3 -m media_house.cli discover import .media_house/nagpur-review.json \
  --source-id node/123
```

Repeat `--source-id` for multiple reviewed objects, adding `--confirm-import`
and `--researcher` only when ready. Without a selection, all valid normalized
records in the file are selected. Merely supplying `--researcher` does not
approve import. A confirmed import without a nonempty researcher fails before
opening SQLite. The local researcher is an attestation, not authenticated identity.

The integration converts records to a temporary lead-pipeline CSV and calls
`MediaHouseStore.import_csv`. The store's row validation, normalization,
deduplication, transaction, scoring and opt-out/permission merges remain
authoritative. Preview uses that same pure row validator. If any selected row
fails CSV validation (for example a malformed supplied website), the selected
batch is rejected atomically. Preview the errors and select valid IDs rather
than silently replacing source facts. A source-request failure never opens or
writes the database.

New discovery leads have `verified_status=discovered`, `lead_status=new`,
`fit_confidence=unknown`, `channel_permission_status=unknown`, and
`opt_out=unknown`. The exact fit rationale is:

> Public source category/location match only; customer need is unknown.

Names, matched tags, stable `node/123` / `way/456` / `relation/789` identifiers,
OSM object URLs, coordinates or centers, retrieval time, source name, public
website/contact tags, attribution and license are retained. Structured JSON in
CSV notes and source evidence preserves these facts and explicit
`source_returned_unverified`, unqualified, no-confirmed-pain flags. Only the
allowlisted business website/contact tags are extracted; `contact:name`, staff
identities and other personal-detail tags are not used. Contact name/role stay
unknown. A returned email or phone indicates a possible channel, **not consent**.

Missing website/contact/software fields imply nothing about automation or
customer pain. Scores remain the existing research-prioritization heuristic,
not qualification. Existing opt-outs/blocks remain protected. Existing known
channels, explicit permission decisions, verified status, human fit rationale,
and later-stage lead states are preserved by discovery merge rules; the new
source row still retains its own unknown/unverified evidence values. A discovery
row cannot promote a lead to verified or qualified.

### Counts and result handling

- `source_returned`: raw element count in the response.
- `discovered`: valid, named normalized source records retained within the cap.
- `selected`: records selected for import review.
- `accepted`: selected rows that pass CSV validation; on confirmed success,
  equals `imported`. A preview reports eligibility, not database writes.
- `imported`: rows accepted by `import_csv`, including matches to existing leads.
- `new_leads`: prospects newly created by the store.
- `duplicate_records`: accepted rows matched to existing or earlier-in-batch
  businesses. A repeated import can have `imported > 0` and `new_leads = 0`.
- `invalid`: malformed/missing-name/missing-location source records plus selected
  rows failing CSV validation. Source-invalid records also count as skipped.
- `skipped`: source records skipped for reported reasons, plus unselected IDs.
  Repeated source objects, unmatched categories, nodes outside the bbox and cap truncation have separate
  reasons. CSV-invalid selected rows block the batch, rather than silently importing
  the remainder.

New/duplicate/imported counts are zero during preview and
`database_deduplication_checked=false`; no database estimates are made. The run
preview shows source counts and zero import counts. The complete JSON retains
all records and reason counts. Missing names and malformed individual elements
are skipped with counts. Invalid envelopes, invalid JSON and Overpass error
remarks (even with HTTP 200 and partial elements) are typed failures. Empty
successful results are distinct from a failed fetch.

### Bounds, cache, rate limits and recovery

| Setting | Default / enforced limit |
|---|---|
| Bbox | Required; increasing coordinates, no antimeridian crossing; each span ≤ 0.5°, spherical area ≤ 500 km² |
| Filters | Required; 1–5 distinct filters; simple OSM keys ≤ 64 characters, values ≤ 100 characters |
| Results | Default 25; 1–200; no auto-pagination |
| Timeout | Default 25 seconds; 1–60 server seconds; HTTP timeout is 5 seconds longer |
| Cache | `.media_house/discovery-cache`; TTL default 86,400 seconds (one day), range 0–604,800 (seven days) |

The cap bounds output, not all server-side search work. Public Overpass services
have usage policies, limited capacity and no guaranteed availability. Use narrow
pilot requests, respect the chosen endpoint's policy, and do not loop requests,
rotate endpoints to evade limits, or treat the results as a complete business
directory. OSM may be missing, outdated or incorrectly tagged; way/relation
centers can lie outside a query bbox even when the geometry intersects it.

Successful normalized result JSON is cached under a hash of the endpoint,
geography, bbox and query/version. Cache policy/path do not change identity.
Writes use a same-directory temporary file, flush/fsync and atomic replacement;
failed writes retain the previous entry. Failed requests, malformed envelopes,
service-error responses, and results containing malformed elements/locations
are not cached. Missing-name skips alone can be cached. Cache reuse retains the
original retrieval timestamp rather than pretending it was rechecked.

For offline reuse, repeat the **same query options** with `--cache-only` instead
of `--confirm-network`. Expired/missing caches fail without accessing the source.
`--force-refresh --confirm-network` bypasses a cache; it cannot be combined with
`--cache-only`. A zero TTL disables fresh-cache reuse. `--cache-dir` and
`--cache-ttl` are available on plan/run. Saved import files do not expire under
the cache TTL: review their retrieval date before approving an old file.

Recovery is deliberate and manual:

1. **429 / Retry-After:** wait for the indicated seconds or HTTP date, follow the
   endpoint policy, and reuse a fresh cache where possible. No automatic retry.
2. **403 / redirect:** check endpoint access policy or the intended interpreter
   URL before another explicitly confirmed request.
3. **5xx / timeout / network / Overpass remark:** reduce the bbox/filter scope,
   check service availability separately, then retry later only if appropriate.
   An expired cache is not silently presented as fresh.
4. **Malformed/corrupt cache:** inspect/remove the affected hash file or explicitly
   confirm a force refresh. Corruption never silently triggers a request.
5. **Disk-write failure:** fix space/permissions and retry saving; the previous
   complete cache/output file remains intact. Reuse a successful cache to avoid
   another source request.
6. **Import validation/identity conflict:** inspect preview errors and saved facts,
   review existing evidence, select valid IDs, then approve a new atomic batch.
   Saved JSON consistency checks reject altered safety flags/counts/metadata;
   files are local evidence artifacts, not authenticated proof of source truth.

Caches, result files and SQLite are local operator-managed data. Remove stale
artifacts when no longer needed; this milestone supplies no retention job,
tenant access controls or production data-handling system.

### OpenStreetMap attribution and license

Data source: **© OpenStreetMap contributors**, made available under the
**Open Database License (ODbL) 1.0**. Overpass is the query service, not a business
verification service. Retain the attribution and license metadata when using or
sharing data and review ODbL attribution/share-alike requirements for public
database redistribution or derived databases:

- https://www.openstreetmap.org/copyright
- https://opendatacommons.org/licenses/odbl/1-0/

Public availability does not establish accuracy, outreach permission, confirmed
customer need, or an exemption from the selected service's usage policy. One
operator-triggered live smoke request was executed on 2026-10-13 against
`overpass-api.de` for the documented narrow Nagpur bbox and
`amenity=restaurant`, with `max-results=5`: the endpoint returned successfully
with `source_returned=0` and `discovered=0`. This verifies one successful empty
response path, not endpoint-wide coverage or business-data quality. No SQLite
import or outreach followed that request.
