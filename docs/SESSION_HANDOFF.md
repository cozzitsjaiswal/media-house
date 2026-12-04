# Session Handoff — Media House

**Purpose:** Resume checkpoint after **Phase 4 (static Web UI)** on
`feat/phase4-web-ui`.

---

## 1. Exact repository, branch and commit

- **Canonical repository:** `/home/nazarax/media-house`
- **Branch:** `feat/phase4-web-ui` (created from `feat/phase3-live-adapters`, no upstream configured)
- **Push status: NOT PUSHED.** No remote, merge, or deploy operation was performed.
- **Base commits present:** `1273779 fix: make outreach adapter failures retryable`, `9bce08b feat: add pluggable outreach delivery and signed webhooks`.
- **Working tree:** Phase 4 UI work is committed on this branch (see §26); the
  tree is clean and the branch remains unpushed.
- **Separate diverged clone:** `/home/nazarax/Media House` was not modified.

---

## 2. Phase 10 (committed in `79a5467`)

Tenant-scoped meeting records: a `meetings` table whose `send_performed` column
is pinned to 0 by a CHECK constraint, store CRUD, a
`SCHEDULED -> COMPLETED | CANCELLED | NO_SHOW` lifecycle, and API routes for
create, list/detail, patch and the three transitions. No calendar, email or
messaging calls exist anywhere in the feature.

---

## 3. Phase 10B changes (uncommitted)

1. **PATCH cannot move the lifecycle.** `status` is no longer an accepted PATCH
   field; any request containing it is a 400 with
   `errors=["status_not_patchable"]`, and nothing in the body is applied. The
   dedicated `/cancel`, `/complete` and `/no-show` endpoints are the only way to
   transition a meeting. `_validated_changes` no longer needs the meeting row.
2. **Meetings carry their own company, so history survives a prospect delete.**
   `meetings.company_id` is a new nullable FK to `companies`, written at create
   time from the authenticated caller. A meeting whose prospect row disappears
   keeps its `company_id`, stays stored, remains in its company's listing and
   detail route, and keeps working through the lifecycle; it is returned with
   `"detached": true` and `prospect_id: null`. Another company still gets 404.
3. **Non-destructive schema evolution.** `_ensure_meetings_schema()` runs on
   every store connection (and after `restore()`): it adds `company_id` with
   `ALTER TABLE meetings ADD COLUMN ... REFERENCES companies(id) ON DELETE SET
   NULL` when an older database lacks it, creates `meetings_company_index` and
   `meetings_prospect_index`, then backfills
   `company_id` from the meeting's prospect. It is idempotent. No table is
   dropped, rebuilt or truncated; no data is deleted.
4. **Unattributable legacy rows stay invisible.** A meeting with `company_id
   IS NULL` (prospect already gone before the migration) is never guessed into a
   tenant: it is excluded from every listing and returns 404 on detail. It is
   preserved on disk for explicit operator reconciliation.
5. **IANA timezone validation.** `timezone` is checked with `zoneinfo.ZoneInfo`
   on create and PATCH: unknown zone names are 400s. The module raises at import
   with a clear message when the host has no IANA database, instead of silently
   using the machine's local zone. Naive `scheduled_at` values remain rejected;
   offset-aware values are normalized deterministically to `...Z`.
6. **Indexes for meeting lookups.** `meetings_company_index (company_id)` and
   `meetings_prospect_index (prospect_id)` are created by
   `_ensure_meetings_schema()` *after* the column exists, so they are safe for
   a legacy database too (`CREATE INDEX IF NOT EXISTS`; no table rebuild).
   `EXPLAIN QUERY PLAN` confirms `meetings_prospect_index` serves
   `WHERE prospect_id = ?` (and the company+prospect filter), while
   `meetings_company_index` serves `WHERE company_id = ?`; detail lookups use
   the integer primary key. The migration test asserts both indexes and the
   prospect query plan.

---

## 4. Verification results (actual command output)

Environment: repo-local `.venv` (Python 3.12).

| Command | Exit | Result |
|---|---|---|
| `pytest tests/test_api.py -q -k meeting` | 0 | 12 passed, 27 deselected |
| `pytest tests/test_api.py -q` | 0 | 39 passed, 1 warning |
| `pytest tests/ -q` | 0 | 104 passed, 51 skipped, 59 subtests passed |
| `python -m unittest discover -s tests -q` | 0 | Ran 104 tests, OK (skipped=2) |
| `python -m compileall -q media_house media_house_api tests` | 0 | OK |
| `python -m py_compile media_house/store.py media_house_api/routers/meetings.py tests/test_api.py` | 0 | OK |
| `uv lock --check` | 0 | lockfile consistent |
| `git diff --check` | 0 | no whitespace errors |

Coverage added in 10B: PATCH status rejection (single and mixed bodies, every
status value), detached-meeting ownership/listing/detail/transitions plus
cross-tenant 404s and the unattributed legacy row, IANA accept/reject cases and
offset normalization, legacy-table column addition and index creation, and the
idempotent backfill.

Not verified: no uvicorn server, live HTTP client, browser or load test. All
evidence is the in-process `TestClient` suite.

---

## 5. Behaviour the next phase may rely on

- Every meeting route requires a company scope; a caller with `company_id = None`
  (the bootstrap admin) gets 403 on create and on access.
- Listing is `WHERE company_id = ?`; the optional `prospect_id` filter is also
  verified for ownership before use.
- Transitions require `SCHEDULED` and take ownership from the meeting row, so
  detached meetings still transition.
- `send_performed` is forced to 0 by a CHECK constraint and is never accepted as
  input.
- Meeting timestamps are stored normalized as `YYYY-MM-DDTHH:MM:SSZ`; `timezone`
  is validated metadata and does not shift the stored instant.
- `timezone` accepts IANA names only (`UTC`, `Asia/Kolkata`, `America/New_York`);
  `UTC+05:30` and invented names are 400s.

---

## 6. Known gaps / unresolved work

- No optimistic concurrency on PATCH; last write wins, `updated_at` is refreshed
  but not a precondition.
- `timezone` has no scheduling semantics yet (no reminder/calendar feature), so it
  is metadata only.
- Legacy meetings with `company_id IS NULL` remain invisible to the API by
  design; reconciling them needs a deliberate operator decision, not a guess.
- The CLI and README have no meetings surface; `DATA_RETENTION.md` and
  `PAID_PILOT_PLAN.md` do not mention meetings.
- IANA timezone data is a host dependency (system `tzdata` or the `tzdata`
  package), documented in `README.md`; it is not pinned in `pyproject.toml`.
- No pagination on `GET /meetings`; fine at current volumes.

---

## 7. Next safe steps

1. Review and, when authorized, commit Phase 10B on `fix/p8-workflow-increment`.
   Do not push or merge without a separate instruction.
2. Decide whether legacy unattributed meetings should be reconciled, archived, or
   left invisible before any real pilot data exists.
3. If scheduling semantics are added later, interpret `scheduled_at` with the
   stored `timezone` explicitly and keep naive input rejected.

---

## 8. P10D addendum — authentication auditing and throttling

This section supersedes the HEAD and working-tree notes in §1 for the
authentication work only. Current state: branch `fix/p8-workflow-increment`, HEAD
`bc2d833` ("P10D: audit user creation"), clean working tree, not pushed.

**Audit events.** Successful `POST /auth/register` calls write a `user_created`
event; successful `POST /auth/reset-password` calls write a `password_reset`
event. Both name the acting administrator in `actor` and keep target identifiers
in `metadata` (`actor_id`, `target_email`, `company_id`, plus `role` for
registrations and `target_user_id` for resets), because `audit_events` has no
dedicated actor/tenant columns. They are readable with
`GET /api/audit-events?action=user_created` (unscoped administrator only).

**`X-Audit-Recorded`.** The auth database and the CRM database are separate
SQLite files, so the audit insert runs after the user/credential change commits
and cannot share its transaction. It is best-effort: `201`/`204` responses carry
`X-Audit-Recorded: true` when the row was persisted and `X-Audit-Recorded: false`
when it was not, in which case an ERROR is logged with actor/action/object. The
business change is never reported as failed. `CORSMiddleware` uses
`expose_headers=["*"]`, so browser clients on an allowed origin can read the
header; that wildcard is only effective for non-credentialed requests (this API
does not enable CORS credentials).

**Login throttling and lockout.** `POST /auth/login` counts failures per submitted
email address (5 per 15 minutes) and per client IP (20 per 15 minutes). A locked
key returns `429 too_many_attempts` with `Retry-After`, before the password is
checked, and the request that crosses the threshold is itself the 429. A
successful sign-in clears both counters. Unknown and known addresses take the
same path, so the lockout is not an existence oracle. An address that does not
exist is still verified against a throwaway PBKDF2 hash, so a failed sign-in
costs the same hashing time either way (measured medians 95.4 ms vs 94.8 ms,
ratio 1.01x, before the fix 95 ms vs 0.015 ms). The app also gains one PBKDF2
computation at import to build that dummy hash. State is in-process and per app
instance: a restart clears it, and separate workers do not share counts.

**Client IP behind a proxy.** `MEDIA_HOUSE_TRUSTED_PROXIES` lists the proxy
addresses/networks the deployment controls. `X-Forwarded-For` is read only when
the TCP peer is in that list, and the chain is walked right to left to the
first untrusted hop; malformed headers, untrusted peers and all-trusted chains
fall back to the peer. With no configuration the header is never trusted, so a
reverse-proxy deployment must set it or every visitor shares the proxy's IP
bucket (20 failures would lock out all of them). A bad entry raises
`ValidationError` during `create_app`, so the process fails to start. Unit tests inject a fake clock for lockout expiry, the
sliding window and both thresholds (`tests/test_throttle.py`), and
`tests/test_client_ip.py` covers spoofing, chained and malformed headers.

**Admin creation.** Only an unscoped (company-less) administrator may create
accounts at all. A company-scoped administrator receives
`403 insufficient_role` for every registration, refused before any email or
company lookup, because `409 user_exists` versus `201` let a tenant admin probe
whether an address existed in another tenant (and an opaque response would
still be detectable by registering and then signing in). Company-scoped roles
are created by an install-wide administrator, which sets `company_id` at
provisioning time. `GET /auth/users` is admin-only and scoped: a company-scoped
administrator gets only its own company's accounts (no company-less accounts,
no other tenant), while an unscoped administrator sees all. Out-of-company
reset targets return `404` with the same body as an unknown address.

**Invitations (phase 1, manual delivery).** A scoped admin creates an invitation
with `POST /auth/invitations` (`operator`/`viewer`, own company only) and always
receives `202 {"status": "invited"}`; creation performs no user lookup and never
returns a token, so it cannot be used to probe addresses. `GET
/auth/invitations` is scoped the same way as `GET /auth/users`. To deliver the
link manually, an install-wide administrator calls `POST
/auth/invitations/{id}/link`, which rotates the token (7-day expiry) and returns
it once; a scoped admin is refused, so it cannot redeem its own invitation and
observe whether an account was created. `POST /auth/invitations/{token}/accept`
is public, takes only a password, and creates the account with the role and
company stored on the invitation row; the token is single use and every failure
(invalid, used, expired, address already registered) returns the same `400
invalid_invitation`. Tokens are stored as SHA-256 digests in the new
`invitations` table; rows are audited as `invitation_created`,
`invitation_link_issued`, `invitation_accepted` and `invitation_revoked`. A
partial unique index (`company_id`, `email` where unaccepted and unrevoked)
keeps at most one pending invitation per company and address; re-inviting
refreshes that row (new name/role/expiry, token cleared) so previously issued
links stop working, while a revoked or accepted row stays as history and the
next invitation is inserted. `DELETE /auth/invitations/{id}` revokes a pending
invitation in the caller's company and clears its token; accepted, already
revoked and other-tenant ids return `404`. No email is sent yet.

**Password reset links (manual delivery).** `POST /auth/users/{id}/password-reset`
(admin only) opens a reset request; a scoped admin may target only its own
company's accounts, and other-tenant ids return the same `404` as unknown ones.
The response is `202 {"status": "reset_requested", "reset_id": <id>}`. It
returns the request id (not a credential, since only the install-wide admin can
turn it into a link) but never a token, and a refreshed request reuses the same
row and id.
`POST /auth/password-resets/{id}/link` is install-wide only, rotates the token
(24-hour expiry) and returns it once for manual handover; re-requesting refreshes
the single pending row (`user_id` partial unique index) and clears the old token,
so earlier links stop working. `POST /auth/password-resets/{token}/accept` is
public, sets the new password and deletes every session for the user in one
transaction; invalid, used and expired links all return `400 invalid_reset`. Rows
are audited as `password_reset_requested`, `password_reset_link_issued` and
`password_reset_completed`. Session tokens themselves are now stored as SHA-256
digests: `sessions.token` holds the digest, the raw bearer token is returned once
by sign-in, and auth files from earlier builds are rewritten on first open under
`PRAGMA user_version = 1`.

**Account deactivation and role change.** `POST /auth/users/{id}/deactivate`
and `POST /auth/users/{id}/reactivate` (admin only) flip `users.deactivated_at`;
deactivation also deletes all of the account's sessions in the same transaction.
Sign-in for a deactivated account performs the normal PBKDF2 check and then
returns the same `401 invalid_credentials` as a wrong password, so the response
cannot confirm that the address exists. `get_current_user` additionally refuses
a session whose account is deactivated. `PATCH /auth/users/{id}/role` accepts
`admin`, `operator` or `viewer`; the role is read from the account row on every
authenticated request, so a change (including demotion) applies immediately
without revoking sessions. All three endpoints are company-scoped: a scoped
administrator gets `404 user_not_found` for another tenant's account, identical
to an unknown id, and may not grant the `admin` role (`403 insufficient_role`,
matching the invitation rule). An administrator may not change its own role or
activation state (`400 cannot_modify_self`), which also prevents an install-wide
admin from stranding the install. Rows are audited as `user_deactivated`,
`user_reactivated` and `user_role_changed` (with `previous_role` and `role`), and
auth files created before `deactivated_at` existed get the column added on open.

**Password policy.** Every path that sets a password enforces 8 to 128
characters (`security.MIN_PASSWORD_LENGTH` / `MAX_PASSWORD_LENGTH`) and at least
one non-whitespace character, returning `400 invalid_password` otherwise:
`POST /auth/register`, invitation acceptance, reset-link acceptance and the
direct admin `POST /auth/reset-password`. A whitespace-only password (including
one that is long enough) is rejected on all four paths; whitespace around real
characters is allowed. Rejected accept attempts do not consume the single-use
token, and the direct reset checks the policy after the tenant lookup so a scoped
admin still cannot distinguish an unknown address from a foreign one. Sign-in
deliberately does not enforce the policy, so accounts created before it keep
working; the bootstrap administrator comes from configuration and is not policed
either.

---

## 9. Explicit non-actions in this phase

No reset, clean, stash, branch switch, commit, push, merge, deploy, destructive
migration, or customer contact. All test data is synthetic and generated inside
per-test temporary databases.

---

## 10. P10D addendum — session listing and revocation (commit `d1fb09f`)

This section supersedes the HEAD and working-tree notes in §1 and the HEAD line
in §8 for the session work. Current state: branch `fix/p8-workflow-increment`,
HEAD `d1fb09f` ("P10D: scope session listing and revocation to the caller's
company"), clean working tree, not pushed.

**What changed.** The uncommitted session endpoints had a cross-tenant hole, a
token-digest leak and no audit trail. They are now company-scoped, column
allowlisted and audited:

- `GET /auth/sessions` (admin only) returns `id`, `user_id`, `user_email`,
  `company_id`, `created_at`, `expires_at`, `ip` and `user_agent` for live
  sessions, ordered by id. The query selects an explicit column list, so
  `sessions.token` (the SHA-256 bearer-token digest) is never read into the
  response. Rows with `expires_at <= now` are filtered in the query, so the
  listing agrees with the revocation paths on what an active session is. A
  company-scoped administrator lists only accounts with
  `users.company_id = <caller's company>`; the install-wide (company-less)
  administrator lists every company.
- `POST /auth/sessions/{session_id}/revoke` (admin only) deletes one session and
  answers `204`. The store joins `sessions` to `users` and applies the same
  `company_id` predicate, so a foreign id resolves to no row and the router
  raises `404 session_not_found` — byte-identical to an unknown id, which keeps
  the endpoint from probing or cutting off other tenants. Absence is still
  checked before deletion. A successful call writes `session_revoked` with
  `actor_id`, `target_user_id`, `target_email` and `company_id`, and sets
  `X-Audit-Recorded`.
- `POST /auth/users/{user_id}/sessions/revoke` (admin only) replaces the earlier
  `POST /auth/sessions/revoke-all`, which was `admin_only` but self-only and
  duplicated `DELETE /auth/revoke`. It revokes every live session of a target
  account *without* changing the password or deactivating the account: the
  account keeps working and can sign in again. The target passes through the
  same `_scoped_target_user` lookup as the other account-management routes, so
  other tenants get `404 user_not_found` identical to an unknown id. The
  response is `200 {"revoked": <count>}`, the row is audited as
  `sessions_revoked` (with `revoked` in `metadata`), and `X-Audit-Recorded`
  reports the outcome.
- `DELETE /auth/revoke` is unchanged: any authenticated caller can revoke all of
  its own sessions (`204`, or `401 missing_or_invalid_token` when none are
  live). It is the self-service path; the two admin endpoints are for another
  account.

**Implementation notes.** `AuthStore.list_sessions(company_id=None)` and
`AuthStore.revoke_session(session_id, company_id=None)` take the optional scope
and apply it in SQL (`u.company_id = ?` on the `sessions`↔`users` join), not in
Python, so the row never leaves the database when it is out of scope. The bulk
path reuses the existing `delete_sessions_for_user` rather than adding a second
helper; the duplicate `revoke_sessions_for_user` store method was removed.
Audit writes remain best-effort and post-commit, because the auth and CRM
databases are separate SQLite files. As with other integer path parameters, a
non-numeric `{session_id}` is a `422`, not a `404`.

**Tests added in `tests/test_api.py`.** `test_session_listing_is_scoped_and_hides_token_digests`,
`test_session_listing_skips_expired_sessions`, `test_session_revocation_is_scoped_and_audited`,
and `test_bulk_session_revocation_is_scoped_and_audited`. They use the two-tenant
fixture, assert the digest is absent from the listing, assert expired rows are
excluded, assert a foreign id returns the same `404 session_not_found` as an
unknown id and does not delete the row, assert bulk revocation is
company-scoped and leaves the target able to sign in, and read the audit events
back through `GET /api/audit-events?action=...`.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests -q` | 0 | 185 passed, 51 skipped, 1 warning, 78 subtests passed |
| `.venv/bin/python -m pytest tests/test_api.py -q -k session` | 0 | 7 passed, 92 deselected |

Not verified: no live server, HTTP client, browser or concurrency test. All
evidence is the in-process `TestClient` suite.

---

## 11. P10D addendum — email identity and session metadata (commits `7605823`, `ce48aa6`, `69d276a`)

Covered commits: `7605823` (email identity and session metadata), `ce48aa6`
(case-insensitive pending invitations) and `69d276a` (README and this section).
Branch `fix/p8-workflow-increment`; nothing is pushed. This section covers the
work after §10 and is the authoritative description of email handling.

**Email identity (`7605823`).** Addresses had no canonical form: `users.email`
was `UNIQUE` case-sensitively and every lookup matched the string exactly. One
person could therefore hold two accounts that differed only by case, and
sign-in failed for any spelling other than the one used at creation. The new
`security.canonical_email()` (strip, lowercase) is applied on every write and
lookup:

- `AuthStore.create_user` canonicalizes before its duplicate check and before
  the `INSERT`, and converts an `users.email` uniqueness `IntegrityError` into
  the same `ValueError` the pre-check raises, so a racing write behaves like the
  ordinary duplicate.
- `AuthStore.get_user_by_email` canonicalizes its argument and compares with
  `COLLATE NOCASE`, so an older non-canonical row written by a previous process
  is still reachable.
- `create_invitation` canonicalizes the stored address, and
  `accept_invitation` canonicalizes again when it creates the user, so a legacy
  invitation row cannot introduce a non-canonical account.
- The login throttle key now uses the same helper instead of its own
  `strip().lower()`.

**Migration (`7605823`).** `_migrate_user_emails()` runs on every `AuthStore`
open and is idempotent. It rewrites rows whose stored address differs from the
canonical form and then creates
`idx_users_email_nocase`, a unique index on `users(email COLLATE NOCASE)`.
If two existing accounts already collapse onto one address the migration
raises a `ValueError` naming the address and both row ids, leaves every user
row untouched and does not create the index; the API does not start. Merging or deleting an account is deliberately left to
the operator, and the error text says so.

**Pending invitations (`ce48aa6`).** The partial unique index allowed one
pending invitation per `(company_id, email)` with a case-sensitive comparison,
so `Hire@Local` and `hire@local` could both be pending and a re-invite under a
different casing inserted a second row instead of refreshing the first.
`_ensure_pending_invitation_index()` now:

1. detects an index definition that lacks `COLLATE NOCASE` and drops it, so
   normalization cannot collide with the old constraint;
2. rewrites every stored invitation address to canonical form, including
   accepted and revoked rows;
3. keeps the newest pending row per `(company_id, email)` — the link an operator
   is most likely to hold — and revokes the rest with `revoked_at` set and
   `token_hash` cleared;
4. recreates `idx_invitations_pending` as
   `ON invitations(company_id, email COLLATE NOCASE)` with the same
   `WHERE accepted_at IS NULL AND revoked_at IS NULL` predicate.

The existing `ON CONFLICT(company_id, email) WHERE ...` upsert in
`create_invitation` still matches the rebuilt index (verified: SQLite matches a
partial index conflict target that repeats the `WHERE` clause, and the column
collation comes from the index). No query changed.

**Session metadata (part of `7605823`).** `AuthStore.authenticate()` accepts
`ip` and `user_agent` keyword arguments and hands them to `create_session()`,
which already had the columns. The login route passes the trusted-proxy-aware
`client_ip` it resolves for throttling and `request.headers.get("user-agent",
"")`, so a request without the header records an empty string rather than
failing.
Before this, `ip` and `user_agent` were always empty because the only caller
passed neither, which made the listing added in §10 unable to answer where a
session came from. Two dashboard-visible consequences: `GET /auth/sessions`
now returns real values, and sessions created before the change still show
empty strings.

**Tests.** `tests/test_api.py`:
`test_email_identity_is_canonical_and_case_insensitive` (register a padded,
mixed-case address, sign in with three spellings, expect `409 user_exists` for
another casing and exactly one listed account),
`test_login_records_session_ip_and_user_agent` (login with an explicit
`User-Agent`, then read it and `testclient` back from the admin session
listing), and `test_reinvite_matches_a_case_variant_address` (two casings yield
one pending invitation). `tests/test_auth_migrations.py`:
`EmailIdentityMigrationTest.test_existing_addresses_are_canonicalized_on_open`,
`EmailIdentityMigrationTest.test_conflicting_casings_abort_the_migration_without_changes`,
and `InvitationMigrationTest.test_case_variant_pending_invitations_are_merged_case_insensitively`
(three casings collapse to canonical rows, oldest two revoked with cleared
tokens, a fourth casing rejected by the index, only the newest link redeems).

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests -q` | 0 | 191 passed, 51 skipped, 1 warning, 78 subtests passed |

Not verified: no live server, HTTP client, browser or concurrency test. All
evidence is the in-process `TestClient` suite. Downgrading a binary after the
index rebuild is not tested; an older build's `ON CONFLICT` target would not
match the `NOCASE` index.

## 12. P10D addendum — self-service sessions (commit `4f2d921`)

Covered commit: `4f2d921` (self-service session listing and revocation), plus
the review cleanup committed with this section. Branch
`fix/p8-workflow-increment`; nothing is pushed. This section covers the work
after §11.

**Endpoints.** A signed-in user previously had one lever over its own sessions:
`DELETE /auth/revoke`, which drops every one of them at once. Two account-scoped
endpoints now sit beside the administrator routes, which are unchanged:

- `GET /auth/sessions/me` (any authenticated caller) returns the caller's own
  live sessions — `id`, `user_id`, `user_email`, `company_id`, `created_at`,
  `expires_at`, `ip`, `user_agent` — ordered by id, with `expires_at > now`
  filtered in SQL. It is the same explicit column list as the admin listing, so
  `sessions.token` (the bearer-token digest) is never read into a response, and
  the caller's current session is one of the returned rows.
- `POST /auth/sessions/me/{session_id}/revoke` (any authenticated caller)
  deletes one of the caller's own sessions and answers `204`. It writes
  `session_revoked_self` best-effort after the delete commits and reports the
  outcome with `X-Audit-Recorded`; the administrator routes keep writing
  `session_revoked` and `sessions_revoked`.

**Ownership.** Both paths reuse `AuthStore.list_sessions()` and
`AuthStore.revoke_session()` with a keyword-only `user_id` argument appended in
SQL (`AND s.user_id = ?`) beside the existing company filter, so another
account's row never leaves the database. Another account's session id — and a
missing one — answers `404 session_not_found` byte-identically, and the foreign
session keeps working. The test proves this by sending a viewer's token at an
administrator's session id. No company predicate is needed on the self-service
path: `user_id` is unique, so it cannot widen the result. Because `user_id` is
keyword-only, the admin call sites that pass a positional company scope were
untouched.

**Audit.** `session_revoked_self` goes through the same best-effort
`_write_audit` helper as the other auth events, so a CRM-database failure is
logged and reported as `X-Audit-Recorded: false` without turning a completed
revocation into an error. The review removed `target_user_id` and
`target_email` from this event: actor and target are the same account, so the
row carries `actor_id` and `company_id` only, matching the self-service
`logout_succeeded` event from the sign-in auditing work. No row contains a
token or digest.

**Tests.** `test_self_service_sessions_list_and_revoke_own_only` in
`tests/test_api.py` registers a viewer, signs in twice and asserts: `401`
without a token; the listing contains exactly that account's two sessions, with
no `token` field; another account's session id returns `404 session_not_found`
and leaves the administrator's token working; revoking one of the two answers
`204` with `X-Audit-Recorded: true`, kills that token (`401` on `/auth/me`),
leaves the other usable and drops the row from the listing; and the
`session_revoked_self` row has the session as its object and exactly
`{actor_id, company_id}` in `metadata`.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api.py -q -k "self_service_sessions or session_listing or session_revocation or bulk_session"` | 0 | 5 passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 196 passed, 51 skipped, 1 warning, 78 subtests passed |

Not verified: no live server, external HTTP client, browser or concurrency
test; all evidence is the in-process `TestClient` suite. Revoking the caller's
*current* session is allowed by design but is not exercised end to end — the
test revokes the other session. The two-tenant fixture does not add a
self-service case for a company-scoped administrator; the path is scoped by
`user_id`, not by role.

## 13. P10D addendum — self-service password rotation (commits `2a9f6a8`, `f2bccbb`)

Covered commits: `2a9f6a8` (the endpoint), `f2bccbb` (the session-exclusion
cleanup) and the current-password throttling committed with this section.
Branch `fix/p8-workflow-increment`; nothing is pushed. This section covers the
work after §12.

**Endpoint.** Until now a password could only be rotated by an administrator
(`POST /auth/reset-password` or a reset link), so a user who suspected a
compromise had to wait for someone else. `POST /auth/password-change` (any
authenticated caller) takes `current_password` and `new_password` and answers
`204` with `X-Audit-Recorded`. Refusals are distinct: `401` without a session,
`400 invalid_current_password` when the confirmation is wrong, `400
invalid_password` when the new password fails the shared 8–128-character
policy, and `429 too_many_attempts` with `Retry-After` while the account's
failure counter is locked.

**Order and transaction.** The handler checks in this order: authentication
(`get_current_user`, which also rejects a deactivated account), then the
existing lockout, then `verify_password(current_password, ...)` against the
account row, then the policy on the new password. Only after all of that does
`AuthStore.change_password()` run, and it performs the hash `UPDATE` and the
session `DELETE` in one `with self.connection` transaction, computing the hash
inside it. The session that made the request is excluded by its bearer-token
digest (`AND token != ?`, hashed in the store) rather than by an id the router
had to look up a second time; the store returns the number of deleted sessions
for the audit row. A wrong current password therefore costs one PBKDF2 check
and writes nothing, and there is no moment where the new hash is live while
pre-change tokens still are. The audit write happens after the commit and is
best-effort, like every other auth event.

**Throttling.** Wrong `current_password` values advance the same email-keyed
`LoginThrottle` that `POST /auth/login` uses (5 failures per 15 minutes, 15
minute lockout), and a successful change clears that key. The lockout is
checked before the password, so a locked account cannot use this endpoint as an
unthrottled oracle, and the request that crosses the threshold is itself the
`429`. Because the bucket is shared with sign-in, a guessing spree also blocks
sign-in for that address and a successful sign-in clears the change counter —
deliberate, since both paths verify the same secret, and consistent with
sign-in already lockable per address. The counter is the sign-in throttle's
record; §18 later moved it into the auth database, so it survives a restart
and is shared by every worker.
Failed confirmations are not written to `audit_events`; only the successful
change is (`password_changed_self`, with `actor_id`, `company_id` and
`revoked_sessions`).

**Tests.** `tests/test_api.py`:
`test_password_change_confirms_the_current_password_and_drops_other_sessions`
(401 without a token, both 400 codes, 204 with `X-Audit-Recorded: true`, the
calling session still valid while the second token gets 401, old password
rejected and new accepted at sign-in, exact audit metadata), and
`test_password_change_throttles_wrong_current_password_guesses` (four 400s,
the fifth guess a 429 with `Retry-After`, the correct password still refused
while locked, and the stored hash unchanged by the guessing).

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api.py -q -k "password_change"` | 0 | 3 passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 199 passed, 51 skipped, 1 warning, 78 subtests passed |

Not verified: no live server, external HTTP client, browser or concurrency
test. Two limits remain by design or by omission. The lockout counter is
in-process, so a restart or a second worker forgets it. And a sign-in that
verifies the old password just before the change commits can insert its session
after the delete, because authentication and the change are separate
transactions; the same race exists on the administrator reset path and is not
closed here.

## 14. P10D addendum — expired-row garbage collection (commit `0120452`)

Covered commit: `0120452` (the sweep), plus the boundary alignment committed
with this section. Branch `fix/p8-workflow-increment`; nothing is pushed. This
section covers the work after §13.

**What and why.** Listings and acceptance paths already treated expired rows as
dead, but nothing deleted them, so `sessions`, `invitations` and
`password_resets` grew without bound and expired tokens and links stayed in the
file indefinitely. `AuthStore._purge_expired_rows()` now runs from the
`AuthStore` constructor, inside the same guard as the migrations and before any
request is served: one transaction with three statements,
`DELETE FROM <table> WHERE expires_at <= ?` for `sessions`, `invitations` and
`password_resets`, all bound to a single `now_iso()` value. Audit events live in
the CRM database and are not touched, so the trail survives cleanup.

**Why it cannot delete a live row.** Both sides of the comparison come from the
same helper pair: `now_iso()` and `expires_at()` format UTC as
`YYYY-MM-DDTHH:MM:SSZ`, so the lexical comparison is a correct time comparison,
and the TTL helpers only ever write future timestamps. Expiry is the sole
predicate — accepted/revoked state and `used_at` are never considered — so a
revoked-but-unexpired invitation and a used-but-unexpired reset request stay
until their window closes, and a row that was live when the file was written is
untouched by a later open.

**Why it cannot change an auth outcome.** Every reader already rejects the rows
the sweep removes: `accept_invitation()` and `accept_password_reset()` reject
`expires_at <= now`, the session listing selects `expires_at > now`, and
`get_current_user()` now also rejects `expires_at <= now`. That last comparison
was strictly `<` before this review, which accepted a token during its expiry
second while the listing and the sweep treated it as over; with second-resolution
timestamps that was a real, if brief, divergence, so it was aligned to `<=` and
pinned by `test_session_exactly_at_its_expiry_is_rejected`. The sweep runs only
at open, so a session revoked in the middle of a process lifetime is not
affected; and because it targets each user's sessions by `expires_at`, it cannot
remove a valid token or link.

**One deliberate consequence.** An expired invitation or reset request is now
deleted rather than kept, so `issue_invitation_link()` and
`issue_password_reset_link()` — which rotate and extend expiry without checking
it — answer `404` for such rows instead of reviving them with a fresh window.
Re-inviting the address, or opening a new reset request, creates a new row. That
matches the intent of an expiry being final, and the migration-dedupe path in
§11 is unaffected because it runs before the sweep on the same open.

**Tests.** `tests/test_auth_migrations.py`:
`ExpiredRowGarbageCollectionTest.test_expired_auth_rows_are_purged_and_live_rows_kept`
creates one live and one expired row of each of the three kinds, reopens the
file, asserts the expired rows are gone while the live session still
authenticates and the live invitation and reset remain, and opens a second time
to show the sweep is idempotent. `tests/test_api.py`:
`test_session_exactly_at_its_expiry_is_rejected` sets a live session's
`expires_at` to the current second and asserts `/auth/me` answers `401` without
waiting for a reopen.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_auth_migrations.py -q -k garbage` | 0 | 1 passed, 7 deselected |
| `.venv/bin/python -m pytest tests -q` | 0 | 201 passed, 51 skipped, 1 warning, 78 subtests passed |

Not verified: no long-running server test (the sweep only runs when the store is
opened, so a process that stays up keeps expired rows until restart), no
two-process concurrent-open test, and no measurement on a large auth file —
`expires_at` has no index, so each delete is a table scan.

## 15. P10D addendum — concurrent throttle, expiry-aware revocation, bootstrap policy, digest claims

Branch `fix/p8-workflow-increment`; nothing is pushed. This section covers the
work after §14.

**What and why.** The whole-series auth review left four P2 items: the shared
`LoginThrottle` was plain mutable state read by FastAPI's request threadpool,
`revoke_session()` still matched an expired row until the next sweep, the
bootstrap administrator's configured password skipped the policy every other
password write enforces, and link redemption claimed a row by id after reading
it, so a link rotated between those two steps could still redeem.

**Throttle concurrency.** `LoginThrottle` now serializes every method on a
`threading.Lock`. Beyond protecting the bucket map, `reserve()` performs the
lockout check and records an in-flight attempt in one critical section; the
login and self-service password-change routes call it as their only check, so
the class exposes no separate read-only probe. A reservation counts toward the threshold until
`record_failure()` resolves it as a counted miss or `release()` gives it back
(login also releases on an unexpected exception), so a burst of concurrent
guesses is capped at the threshold instead of all passing before the first
failure lands. A refusal caused only by other in-flight attempts answers one
second rather than imposing a 15-minute lockout on traffic that might still
succeed. Successful traffic still clears the bucket, and
`password-change` clears the reservation as soon as the current password
verifies, before the policy check on the new one.

**Revocation.** `AuthStore.revoke_session()` filters `s.expires_at > now` in
the same scoped lookup, so an expired session answers exactly like an unknown
id (`404 session_not_found`) and is left for the startup sweep rather than
deleted on demand.

**Bootstrap policy.** `_ensure_admin()` runs `password_policy_error()` on the
configured `MEDIA_HOUSE_ADMIN_PASSWORD` before creating `admin@local` and
raises `ValidationError` naming the setting and the rule (never the value) when
it fails. A generated development password is unaffected; an existing account
is still left untouched, so a policy change cannot lock an operator out of an
account that already exists.

**Digest claims.** `accept_invitation()` and `accept_password_reset()` now
include `token_hash = ?` in the single `UPDATE` that claims the row, matching
the digest they were loaded by. A link rotated by `issue_invitation_link()` or
`issue_password_reset_link()` after the lookup therefore claims zero rows: the
invitation transaction raises and rolls back the user insert, and the reset
transaction returns `None` without touching the password.

**Review cleanup.** A fresh pass over this commit removed the read-only
`retry_after()` probe: every production caller now reserves, and only the unit
tests used the probe. They call `reserve()` and immediately `release()` an
granted slot instead. Three unreachable helpers went with it: the empty-bucket
drop in `reserve()` and `record_failure()` (both branches leave the bucket
non-empty), and the map trim after a lockout (`_make_room()` on insert already
keeps the map at or below `max_keys`). `_expire_lock()` was inlined, since a
expired lock never has failures left to clear.

**Reservation resolution.** Every reservation is resolved on all paths. Login
reserves the email and IP keys, releases any slot it will not use when either
key refuses, releases both if `authenticate()` raises, converts both with
`record_failure()` on a rejection, and drops both with `clear()` on success.
Password change releases nothing explicitly because `reserve()` never grants a
slot on a refusal, converts the slot on a wrong password, and clears it as soon
as the current password verifies. `record_failure()`/`release()` only decrement
a positive `pending`, so a resolution that arrives after the bucket locked (which
zeroes `pending`) cannot double-count. The only auth-outcome change is
intentional and bounded: a request beyond the in-flight cap gets `429` with a
one-second `Retry-After` even with correct credentials, and succeeds on retry;
no lockout is imposed for that case.

**Tests.** `tests/test_throttle.py`:
`test_concurrent_failures_never_exceed_the_threshold` runs 40 threads and
asserts exactly four counted misses and a lockout for the rest;
`test_concurrent_reservations_are_capped` proves 20 simultaneous `reserve()`
calls grant exactly the threshold; `test_reservations_count_toward_the_threshold`
covers release, conversion to a failure and the resulting lockout;
`test_clear_forgets_in_flight_reservations` shows a success drops outstanding
slots instead of holding the key at its limit.
`tests/test_api.py`:
`test_revoking_an_expired_session_reports_it_missing` (expired row, `404`, row
still present for the sweep),
`test_bootstrap_admin_password_must_meet_the_policy` (short configured value,
`ValidationError` naming the setting and rule, value absent from the message),
`test_a_rotated_invitation_link_cannot_be_redeemed` and
`test_a_rotated_password_reset_link_cannot_be_redeemed` (a stale row injected
after rotation claims nothing, the current link still works),
`test_login_releases_throttle_reservations_when_authentication_raises` (an
exception inside `authenticate()` leaves no `pending` entry on either throttle).

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_throttle.py -q` | 0 | 11 passed |
| `.venv/bin/python -m pytest tests/test_api.py -q -k "rotated or expired_session or bootstrap or password_change or login_throttle or login_records or session_listing or session_revocation or releases_throttle"` | 0 | 16 passed, 104 deselected |
| `.venv/bin/python -m pytest tests -q` | 0 | 214 passed, 51 skipped, 1 warning, 78 subtests passed |

`git diff --check` is clean. Not verified: no live server or multi-process
deployment was exercised — the concurrency tests drive the throttle object
directly from threads, and the counters still reset on restart and are not
shared between workers.

## 16. Last administrator invariant (P10D)

A company could previously lose its only administrator: `PATCH
/api/auth/users/{id}/role` demoted it and `POST /api/auth/users/{id}/deactivate`
disabled it, leaving the tenant with nobody able to manage users. Self
modification was already refused, but an install-wide administrator could still
remove a company's last one.

**Guard.** `AuthStore.update_user_role()` and `set_user_active(active=False)`
run a single conditional `UPDATE`: the row is written only when it is not an
active administrator, or when its scope keeps another active administrator. The
scope is `company_id` (company-less install accounts share their own scope via
`company_id IS NULL`), so one tenant's administrators never satisfy another's
count. `_KEEP_ACTIVE_ADMIN_SQL` holds that predicate once for both methods.
Because the count is evaluated by the same statement as the write, two
concurrent removals of a scope's final two administrators cannot both pass;
an earlier version read the count in a separate `SELECT` and could demote both.
Demoting an already-deactivated administrator is allowed because it does not
reduce the number of active admins, and reactivation never raises.

**API.** The role and deactivation routes map the error to `409 last_admin`
("The last active administrator cannot be demoted" / "...cannot be
deactivated") before any audit write, so a refused change leaves the audit
trail untouched.

**Test.** `tests/test_api.py`:
`test_last_company_admin_cannot_be_demoted_or_deactivated` registers the sole
admin of company 1, asserts both operations answer `409 last_admin` with the
account unchanged (still `admin`, still active) and no `user_role_changed` or
`user_deactivated` audit event, then adds a second admin in the same company and
shows deactivate, reactivate and demote all succeed, then registers the sole
admin of company 2 and shows its demotion is still refused.
`test_concurrent_admin_removals_cannot_strand_a_company` races two removals
from a company's final two admins — demotions first, then deactivations — over
two `AuthStore` connections released from a barrier. Exactly one call is
refused each time and exactly one active administrator remains; run against the
earlier read-then-write guard it fails on every attempt (5/5).

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_throttle.py -q` | 0 | 11 passed |
| `.venv/bin/python -m pytest tests/test_api.py -q -k "concurrent_admin_removals or last_company_admin or deactivates_and_reactivates or scoped_admin_manages or role_change_applies or password_change or login_throttle"` | 0 | 10 passed, 112 deselected |
| `.venv/bin/python -m pytest tests -q` | 0 | 216 passed, 51 skipped, 1 warning, 78 subtests passed |

`git diff --check` is clean. Not verified: no live server was exercised; the
guard is covered through the in-process `TestClient` and two local SQLite
connections, not a multi-process deployment.

## 17. A single source cannot lock an account out (P10D)

Five bad passwords from one connection used to lock the *account* for 15
minutes, so an anonymous attacker could keep any known user signed out with
five requests per window, and the victim's correct password was refused with
`429`. The email throttle now records the client address of every failure.

**Policy.** `build_email_throttle()` sets `per_source_max_failures=5` and
`lockout_min_sources=3`. A source that reaches five failures for an account is
refused for that account until its oldest counted failure leaves the 15-minute
window (`_source_wait()`), but the account itself is locked for 15 minutes only
when failures arrive from at least three distinct client addresses. A source
that has spent its quota therefore never closes the account to anyone else. The
per-IP policy is unchanged (20 failures, 15-minute lockout), and the
password-change endpoint shares the email throttle and its per-source limit.

**Reservation cap.** `reserve()` caps attempts *in flight* (`sum(pending)`) at
`max_failures`, not attempts already resolved. Counting resolved failures there
would recreate the same denial: five failures from one source would have
refused every other source with a one-second `Retry-After`.

**Unlock.** `POST /api/auth/users/{id}/unlock-login` clears an account's bucket,
per-source counters included, and returns `{"email", "was_throttled"}`;
`LoginThrottle.clear()` reports whether an attempt would have been refused at
that moment (an active account lockout, or a source that spent its quota), not
merely whether counters existed. The route is
admin-only, company-scoped through `_scoped_target_user` (another tenant's id
answers `404` like a missing one), idempotent, and audited as
`login_lockout_cleared` with `was_throttled`. The per-address throttle is
deliberately untouched, so unlocking an account cannot unthrottle the address
that was attacking it.

**Tests.** `tests/test_throttle.py`:
`test_one_source_cannot_lock_the_account` (five failures from one source refuse
that source only), `test_account_locks_only_across_distinct_sources` (the fifth
failure from a third source locks), `test_a_refused_source_recovers_as_the_window_moves`,
`test_clear_forgets_distributed_failures`,
`test_clear_reports_whether_attempts_were_refused` (a few failures report
`False`; a spent source quota reports `True`).
`tests/test_api.py`:
`test_failures_from_one_source_cannot_lock_out_an_account` (five injected
failures from another address, then the user signs in normally),
`test_admin_unlock_clears_a_distributed_lockout` (429, unlock reporting
`was_throttled: true`, sign-in, second unlock reporting `was_throttled: false`,
two audit rows),
`test_scoped_admin_unlocks_only_its_own_tenant` (`404` for another tenant, `403`
for an operator, `200` inside the tenant),
`test_distributed_failures_lock_the_account_and_are_audited` (seeded failures
from two sources, the API failure from a third crosses the threshold and writes
the single `login_locked_out` row). The single-source login and password-change
tests now expect five counted failures followed by a refused sixth attempt.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_throttle.py -q` | 0 | 15 passed |
| `.venv/bin/python -m pytest tests/test_api.py -q -k "unlock or distributed_failures_lock or one_source_cannot_lock_out or lockout or throttle"` | 0 | 9 passed, 116 deselected |
| `.venv/bin/python -m pytest tests -q` | 0 | 223 passed, 51 skipped, 1 warning, 78 subtests passed |

`git diff --check` is clean. Not verified at the time: no live server or
multi-process deployment; §18 later moved the counters into the auth database,
which addresses the restart and worker limitations noted here.

## 18. Sign-in throttle counters are durable (P10D)

The throttle was a per-process dict keyed by `time.monotonic`, so a restart
forgot every lockout and a second worker had its own counters — silently
weakening the 5-per-15-minute and 20-per-15-minute policies.

**Storage.** `LoginThrottle` now takes the auth database path and keeps three
tables there: `login_throttle_failures(scope, subject, source, failed_at)`,
`login_throttle_locks(scope, subject, locked_until)` and
`login_throttle_pending(scope, subject, source, reserved_at)`. The schema is
created with `CREATE ... IF NOT EXISTS` when a throttle opens, so it travels
with the auth file and needs no separate migration. Indexes cover
`(scope, subject, failed_at)` for counting, `(scope, subject, source, failed_at)`
for the per-source quota, and `(scope, failed_at)` for the expiry sweep, which
deletes across every key in the scope. The two policies are separated by
`scope` (`"email"`, `"ip"`), so an address string can never collide with an
email. A review pass removed the `(scope, subject)` pending index because it is
already the prefix of `(scope, subject, source)`.

**Transactions.** Each public operation runs `BEGIN IMMEDIATE`, performs its
reads and writes, and commits (rolling back on error). That serializes the
check-and-reserve and count-and-lock sequences across processes; an in-process
`threading.Lock` keeps one SQLite connection from being used by two threads at
once, and SQLite's busy timeout makes a competing writer wait rather than fail.
If the `COMMIT` itself fails, the transaction is rolled back so the connection
stays usable instead of failing every later `BEGIN`.

**Semantics preserved.** `reserve` checks the lockout, the per-source quota and
the in-flight cap before writing a reservation; `release` deletes one
reservation in a single statement; `record_failure` resolves one reservation and
either counts the failure or writes the lock and clears the key; `clear` reports
whether an attempt would have been refused and deletes the key's rows. Expired
failures, expired locks and reservations older than `PENDING_TTL_SECONDS`
(2 minutes) are deleted on every operation, for the whole scope, and
`test_expired_state_is_deleted_not_just_ignored` asserts the rows are gone
rather than merely ignored. An expired lock is also ignored on read
(`_lock_wait`) before the sweep reaches it. `PENDING_TTL_SECONDS` is what keeps a worker that
died mid-request from holding a key forever; the old in-memory `max_keys` bound
is gone, since the database is pruned by time instead.

**Cost.** Every sign-in attempt now writes to SQLite (the reservation and then
its resolution), including successful ones, because the other workers have to
see it. That is the price of sharing state without adding Redis. Measured with
`.venv/bin/python scripts/bench_login_throttle.py 500` (both throttles, reserve
plus resolve per attempt, temporary database, warm cache): successful sign-in
mean 0.858 ms, p95 1.158 ms, max 1.875 ms; failed sign-in mean 1.071 ms, p95
1.557 ms, max 2.199 ms. Single-process numbers on this machine; use the script
to spot regressions, not to plan capacity.

**Tests.** `tests/test_throttle.py` (18 passed):
`test_counters_survive_a_restart` (two failures, a fresh instance counts the
third as the lockout), `test_workers_share_reservations` (three reservations on
one instance refuse the fourth on another), `test_workers_share_clears`,
`test_abandoned_reservations_expire` (the TTL frees the key),
`test_expired_state_is_deleted_not_just_ignored` (all three tables are swept),
plus the existing threshold, window, per-source and concurrency coverage now
running against the file. `CrossProcessTest` starts a real second interpreter
through `subprocess` on the same database: one case writes the lockout in the
child and asserts the parent enforces it, the other leaves three reservations
unresolved in the child and asserts the parent still counts the key as full. `tests/test_api.py`:
`test_login_throttle_is_shared_between_workers_and_restarts` opens two apps on
the same auth database, locks an account from the first, sees `429` from the
second, and unlocks it through the second so the first can sign in.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_throttle.py -q` | 0 | 21 passed |
| `.venv/bin/python -m pytest tests/test_api.py -q -k "login_throttle_is_shared or throttle or lockout or unlock or one_source"` | 0 | 9 passed, 117 deselected |
| `.venv/bin/python -m pytest tests -q` | 0 | 230 passed, 51 skipped, 1 warning, 78 subtests passed |
| `.venv/bin/python scripts/bench_login_throttle.py 500` | 0 | success mean 0.858 ms / p95 1.158 ms; failure mean 1.071 ms / p95 1.557 ms |

`git diff --check` is clean. Not verified: no simultaneous multi-process race
(`CrossProcessTest` runs one child at a time) and no sustained-load run of the
benchmark; the numbers above are a single-process, warm-cache measurement.

## 19. Security-critical audit is fail-closed (P10D)

A privileged change used to commit first and only then write its audit row to
the CRM `audit_events` feed, best-effort: if that write failed the response said
`X-Audit-Recorded: false` but the demotion, deactivation, password change or
session revocation had already happened. A change that cannot be recorded is
now not applied.

**Storage.** `AuthStore` owns an `auth_audit(id, actor, action, object_type,
object_id, metadata, occurred_at)` table in the auth database, created with the
rest of `_AUTH_SCHEMA` and indexed by `(action, occurred_at)`. `metadata` is
JSON with sorted keys and no spaces, matching the CRM feed.
`_record_audit(audit)` inserts one row into the caller's open transaction; the
CRM mirror in the other file is written by `_write_audit` and stays
best-effort.

**Threading.** `update_user_role`, `set_user_active` (deactivation),
`change_password`, `accept_password_reset`, `revoke_session` and
`delete_sessions_for_user` accept an optional `audit` dict and insert it inside
their existing `with self.connection` block, after the state write. The admin
reset in `/auth/reset-password` no longer has inline SQL of its own: with no
`keep_token` it is the reset case of `change_password`, so the hash update, the
full session delete and the reset-link invalidation share one transaction with
the audit row. A failing insert raises out of the context manager, which rolls the
whole transaction back; the route then fails with `500` and the previous
role/deactivation/password/session state is still in place. Values the route
cannot know up front are filled by the store before the insert:
`revoked_sessions` (self-service password change), `revoked` (bulk revoke and
logout), and `target_user_id`/`target_email`/`company_id` for an admin session
revocation. `delete_sessions_for_user` skips the row when it deleted nothing,
because a no-op has no state change to record; `accept_password_reset` writes
only after its claim `UPDATE` succeeds.

**Routes.** Each route now builds one audit dict before the mutation, passes it
to the store (fail-closed), and then hands the same dict to `_write_audit` for
the CRM mirror — `X-Audit-Recorded` still describes only that mirror. The
link-reset route reads the reset and its user first so the actor is known before
the redemption transaction; a stale token still answers the same `400` and
writes no row. `session_revoked_self` rows now also carry `target_user_id` and
`target_email`, because the store records the session's owner.

**Tests.** `tests/test_api.py` adds five rollback tests that drop the real
`auth_audit` table, so the transaction's `INSERT` fails on its own and the
endpoint answers `500` through a non-raising client; each also asserts the
unchanged state: role still `viewer`, `deactivated_at`
still `NULL`, self-service password hash unchanged with all three sessions
intact, revoked session still valid, and an admin reset leaving the old hash and
the caller's session in place.
`test_critical_actions_write_a_durable_auth_audit_row` asserts the committed
role change left an `auth_audit` row with the acting admin, the target id and
`previous_role: viewer` in its metadata. The existing
`test_self_service_sessions_list_and_revoke_own_only` expectation was updated
for the added target fields.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api.py -q -k "audit or reset_password or role_change or deactivat or password_change or session"` | 0 | 33 passed, 99 deselected |
| `.venv/bin/python -m pytest tests -q` | 0 | 236 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

Not verified: the tests make the `INSERT` fail by dropping the table, not by a
read-only or full disk, and the CRM mirror remains untested against a mid-write
crash.

## 20. Account creation fails closed; sessions expire when idle (P10D)

**Account creation.** `AuthStore.create_user` and `AuthStore.accept_invitation`
now take the same `audit` dict as the other critical mutations and insert its
`auth_audit` row inside the existing transaction, before the commit. Both routes
fill in the metadata the store cannot know (actor, target email, role, company)
and leave `object_id` for the store to set from the new user's id; the CRM
`audit_events` copy remains best-effort and is still described by
`X-Audit-Recorded`. Two new rollback tests drop the real `auth_audit` table,
post an `register` and an invitation `accept` through a non-raising client, and
assert `500` with no user row; the invitation test also checks the single-use
claim rolled back, so the link is still valid.

**Idle timeout.** `sessions` gained `last_seen_at`, set at sign-in and refreshed
on every successfully authenticated request via `AuthStore.touch_session`.
`get_current_user` rejects a session that has not been seen for
`SESSION_IDLE_SECONDS` (30 minutes in `security.py`), deleting the row so the
token cannot become valid again; the response is the same
`401 missing_or_invalid_token` as an expired or revoked token. The expiry
check still comes first and the absolute 7-day expiry is unchanged. Old auth
files get the column on first open, backfilled from `created_at` so existing
sessions cannot skip the window. `idle_cutoff()` is the single clock helper so
the tests can anchor a stale/recent boundary. Tests cover rejection and
row deletion after the window, and refresh on activity just inside it.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api.py -q -k "audit or idle or invitation or session or reset_password or role_change or deactivat or password_change or register"` | 0 | 50 passed, 86 deselected, 10 subtests passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 240 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

No fault injection at the SQLite file level beyond dropping the table, and the
idle window is not yet configurable per deployment.

## 21. Idle sessions align everywhere; creation audit rows asserted (P10D)

**Session alignment.** `list_sessions`, `revoke_session` and
`_purge_expired_rows` use the same liveness test as `get_current_user`:
`expires_at > now AND COALESCE(last_seen_at, created_at) >
idle_cutoff(SESSION_IDLE_SECONDS, now)`. An idle session is absent from both
listings, cannot be revoked (`404`) and is removed by the startup sweep, so
there is no window where it is unusable but still appears live. Tests cover
hidden/non-revocable idle rows and deletion on the next `AuthStore` open. The
purge docstring also no longer claims that audit rows live in the CRM database.

**Invitation audit simplified.** The route no longer pre-reads the invitation
and builds an audit dict. `AuthStore.accept_invitation` builds it from the
invitation it claims inside the transaction, writes it to `auth_audit`, and
reports it through an optional `audit_out` dict for the CRM mirror. The
store's public return value stays a user dict (the migration tests rely on
it). Two new tests assert durable `auth_audit` rows for registration and
invitation acceptance: actor, action, object type/id and the full metadata.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api.py -q -k "audit or idle or session or invitation or register"` | 0 | 47 passed, 93 deselected, 10 subtests passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 244 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

## 22. Bulk revocation counts only live sessions (P10D)

**Behavior.** `delete_sessions_for_user` now deletes only rows that are live
under the same expiry-plus-idle rule as authentication, so the returned and
audited `revoked` count matches what the caller could actually see and end.
Previously an idle row was deleted and counted, which made an admin revocation
report sessions that were already unusable and made the logout path answer
`204` for a token that no longer authenticated. Tests cover the admin bulk
count with one idle and one live session, and a logout with an idle token
answering `401` with no `logout_succeeded` row.

**Review simplifications.** The idle clock is passed once: `idle_cutoff(now)`
defaults to `SESSION_IDLE_SECONDS`, matching the `expires_at(now, days)` shape,
and the callers no longer import the constant. The `COALESCE(last_seen_at,
created_at)` fallback is gone from the four session queries and from
`get_current_user`: the migration backfills the column and every insert sets
it, so a NULL is treated as expired rather than silently revived. The
invitation audit out-parameter is a plain dict updated in place instead of a
`{"value": ...}` wrapper.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api.py -q -k "bulk or logout or idle or session or audit or invitation"` | 0 | 45 passed, 97 deselected, 3 subtests passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 246 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

## 23. Auth writes serialized, security-state audits fail closed, tokens leave URLs (P10D)

**Serialized writes and throttled touches.** `AuthStore` holds a reentrant
`threading.RLock` for every write, including the `INSERT`/`UPDATE` statement
and its commit, because the default sqlite3 isolation mode starts a deferred
transaction on the first write. `touch_session` now reads `last_seen_at` and
only writes when it is older than `SESSION_TOUCH_SECONDS` (60s), so a burst of
authenticated GETs no longer commits on every request. The idle refresh stays
automatic inside `get_current_user`; there is no separate activity endpoint.
The lock is in-process only — the throttle's `BEGIN IMMEDIATE` still serializes
writers across processes.

**Fail-closed security-state audits.** `reactivate_user` now passes an audit
dict to `AuthStore.set_user_active`, and `set_user_active` skips no-op
reactivations (`rowcount == 0`); the `auth_audit` insert rolls the change back
if it fails. `unlock_login` passes an audit dict to `LoginThrottle.clear`,
which inserts into a new `throttle_audit` table inside the same
`BEGIN IMMEDIATE`, so a failed insert restores every lockout counter. The CRM
mirror remains best-effort; `X-Audit-Recorded` still describes only the mirror.
The stored `was_throttled` flag is added to the CRM mirror but not to the
fail-closed row, which is written before the flag is known.

**Link tokens leave URL paths.** `POST /auth/invitations/accept` and
`POST /auth/password-resets/accept` now take `token` in the JSON body alongside
`password`; the old `/.../{token}/accept` paths are gone. Claim semantics are
unchanged: both stores still match `token_hash = ?` inside the redemption
transaction, and the audit rows identify the invitation/reset by id only — no
raw or hashed token is written to either audit ledger.

**No-store auth responses.** A middleware sets `Cache-Control: no-store` and
`Pragma: no-cache` on every response under the configured `/api/auth` prefix,
including errors; other routes are unchanged.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api_security_followups.py -q` | 0 | 6 passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 252 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

Not verified: cross-process concurrency on the shared auth connection (the lock
is in-process), and a real SQLite I/O failure beyond dropping the audit tables.

## 24. Append-only audit reads and unified pagination (P10D)

**Immutable ledgers and retention.** `auth_audit` and `throttle_audit` now have
`BEFORE UPDATE` triggers that `RAISE(ABORT)`, so a historical row cannot be
edited. No `BEFORE DELETE` trigger was added: `AuthStore.prune_audit(before=)`
and `LoginThrottle.prune_audit(before=)` are the documented retention paths and
delete rows older than an explicit ISO-8601 UTC cutoff. Both run under the
existing write lock/transaction. New indexes cover `(action, occurred_at)`,
`(object_type, object_id, id)` and time-ordered reads in the auth database and
the throttle database.

**Auth audit endpoint.** `GET /api/auth/audit` is admin-only and returns
`{items, next_cursor, has_more}` with `action`, `occurred_from`, `occurred_to`,
`after` and `limit` filters. `format=csv` streams the same bounded page as CSV
with `X-Next-Cursor`/`X-Has-More` headers. A scoped admin sees only rows whose
metadata `company_id` matches its tenant; company-less install rows stay
install-wide. The response inherits the `/api/auth` no-store middleware and
never includes a raw or hashed token because those are not stored in the
ledger.

**Indexed tenant scope.** `auth_audit.company_id` is a real indexed column,
backfilled once from the existing JSON metadata when an older auth file is
opened. The backfill temporarily drops and then restores the immutability
trigger, so no metadata is rewritten. `list_audit(company_id=...)` filters on
the column (with index `idx_auth_audit_company`) instead of parsing JSON, so a
scoped admin's feed is a bounded index search.

**Pagination.** A shared `pagination.py` helper gives `/api/auth/users`,
`/api/auth/invitations`, `/api/auth/sessions`, `/api/auth/sessions/me` and
`/api/audit-events` the same `limit` (default 100, max 500) and `after` id
cursor. The default remains a flat array for existing clients; `paginated=true`
adds the cursor envelope. Store queries fetch `limit + 1` rows with the filter
applied in SQL, under new tenant/liveness indexes, so neither endpoint scans
the whole table to build a page.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_api_audit_pagination.py -q` | 0 | 5 passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 257 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

## 25. Durable autonomous job engine (Phase 2)

**Queue.** `media_house_api/jobs.py` owns a separate SQLite file
(`MEDIA_HOUSE_JOBS_DB`, default `.media_house/jobs.sqlite3`). Writes are
serialized by an `RLock` plus `BEGIN IMMEDIATE`; claiming is one transaction that
selects `status='queued' AND run_after <= now`, increments `attempts`, and sets
`locked_by/locked_at`, so two workers cannot run the same job. Failed attempts
are requeued with exponential backoff (capped at one hour) and a bounded error;
after `max_attempts` the job is `dead_letter`. `recover_stale_locks()` and the
same transaction inside `claim_job()` requeue `running` rows whose `locked_at`
is older than `stale_seconds` (default 300), so a crashed worker never stalls
the queue. `retry` resets failed/dead-lettered jobs; `cancel` only affects
non-running jobs. A per-company partial unique index makes `idempotency_key`
return the existing job instead of inserting a duplicate. Install-wide jobs use
a second partial unique index on the key because SQLite treats NULL tenants as
distinct; legacy duplicates are removed before that index is created.

**API.** `media_house_api/routers/jobs.py` adds tenant-scoped admin/operator
`POST /api/jobs`, `GET /api/jobs` (shared `limit` + `after` cursor pagination),
`GET /api/jobs/{id}`, `POST /api/jobs/{id}/retry` and `POST /api/jobs/{id}/cancel`.
Scope comes from the authenticated user, never the request body. Unknown and
foreign ids return the same `404 job_not_found` envelope, preserving the no-oracle
contract. The API mounts `app.state.jobs` at startup.

**Handlers.** `media_house_api/handlers.py` wires three real jobs with zero new
external dependencies:

- `discover_leads` builds a bounded `DiscoveryConfig` and calls the existing
  Overpass adapter with one explicit network authorization (or loads a saved
  result file), then calls `import_discovery` so normalization, scoring,
  deduplication and prospect upserts remain in `MediaHouseStore`. No send occurs.
- `prepare_outreach_drafts` lists only the job's company, skips prospects that
  already have drafts or are unverified/unscored, and requires an explicitly
  permitted status (`granted` or `not_required_confirmed`) plus a known contact
  channel; blocked/withdrawn/unknown permissions and unknown channels are
  skipped. It calls `create_outreach_draft`, which creates only
  `PENDING_APPROVAL` drafts. No
  approval or send is automated.
- `prune_audit_logs` validates an ISO-8601 cutoff and calls the existing
  `prune_audit(before=...)` helpers on both auth ledgers and both throttles.

**Worker.** `media_house_api/worker.py` exposes `run_once()` for cron/tests and
`run()` for continuous polling. `run()` drains the current job before checking
the shutdown flag and restores any SIGINT/SIGTERM handlers it replaces. The CLI
is `.venv/bin/python -m media_house_api.cli worker [--once] [--max-jobs N]
[--poll-seconds S] [--stale-seconds S]`.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_jobs.py -q` | 0 | 13 passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 272 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

Not verified: multi-process worker contention beyond the SQLite claim
transaction, and a real Overpass request (tests mock the HTTP opener).


---

## Phase 3 — pluggable outreach delivery and signed webhooks

Branch `feat/phase3-live-adapters` from `feat/autonomous-job-engine`.
**NOT PUSHED.** Phase 3 changes cover store schema, adapters, dispatch,
webhook routers, settings, schemas, docs and tests.

- `outreach_deliveries` records each attempt (status, provider, provider id,
  error and timestamps) and has a partial unique index that permits only one
  `sent`/`delivered` row per draft. `open_delivery()` also refuses to open a
  second `queued`/`dry_run`/`sent`/`delivered` row for the same draft.
- Prospect contact columns `contact_email`/`contact_phone` were added through
  a non-destructive migration; an empty destination blocks delivery.
- `DryRunOutreachAdapter` is the default for unset/`dry_run` mode and never
  opens a network connection. `SmtpEmailAdapter` uses `smtplib.EmailMessage`
  only in `live` mode with a host and from address. `WebhookChannelAdapter`
  signs a JSON POST with HMAC-SHA256 and refuses to run when unconfigured.
- `POST /api/outreach-drafts/{id}/dispatch` (operator/admin) only queues a
  job with idempotency key `send-approved-outreach:{id}`. The worker handler
  re-verifies approval, permission, opt-out and destination before resolving
  the adapter; safety failures record `blocked` and never contact a network.
  Adapter construction or send errors record `failed` and raise
  `ValidationError` so the job can retry.
- Signed outreach webhooks are idempotent by `event_id`: `opt_out` updates the
  prospect, cancels queued/failed sends and audits; `bounce` and `reply`
  update the delivery/prospect once. Signed payment webhooks verify the
  invoice amount/currency and UTR before a single PAID transition and audit.
  Both endpoints reject unsigned/badly signed requests (401) and fail closed
  (503) when their secret is absent.

---

## 26. Phase 4 — static Web UI

Branch `feat/phase4-web-ui` (from `feat/phase3-live-adapters`). **NOT PUSHED.**

**Routes.** FastAPI serves a zero-build-dependency UI from
`media_house_api/static/`: `GET /app` (Operator Command Center), `GET /portal`
(Client Portal), and `GET /assets/{path}` for static CSS/JS. HTML responses use
`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`,
`Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, and a restrictive CSP
(`default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self';
img-src 'self' data:; object-src 'none'; frame-ancestors 'none'`).
Asset responses include `X-Content-Type-Options: nosniff` and
`Cache-Control: no-cache`. Asset URLs are not content-hashed, so the browser
revalidates against the `FileResponse` ETag/Last-Modified instead of pinning a
stale script after a fix.

**Auth model.** Browser auth is bearer-token only. The token is stored in
`sessionStorage` only, never in cookies/localStorage/URL params, and is cleared
on logout or a `401` response. UI requests use `Authorization: Bearer ...`.
The UI displays clean handling for `401/403/404/429`, including `Retry-After`.

**Operator Command Center.** Login, password change, invite acceptance, and
password-reset acceptance are POST JSON flows. Tabs cover overview KPIs/health,
prospects/discovery (list/filter/create, CSV import, status update,
`discover_leads` and `prepare_outreach_drafts` enqueue), outreach queue
(approve/dispatch), pipeline ops (meetings, requirements approve, proposals
approve, invoices pay/verify, support tickets, renewals), autonomous jobs
monitor with pagination/retry/cancel, and admin-only companies/users/auth audit
with CSV export.

**Client Portal.** Company-scoped client view backed by `/api/portal/prospects`,
`/api/portal/proposals`, `/api/portal/invoices`, `/api/portal/requirements`,
`/api/portal/outages`, and support ticket submission through
`POST /api/support-tickets`.

**Safety/UX.** Dynamic data is rendered with DOM text APIs and `textContent`;
no `innerHTML`/`outerHTML`/`document.write` sinks are used in static sources.
The layout is responsive and has loading/empty/error states. Paginated views
use `next_cursor`/`has_more`.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_web_ui.py -q` | 0 | 11 passed, 1 warning |
| `.venv/bin/python -m pytest tests -q` | 0 | 307 passed, 51 skipped, 1 warning, 78 subtests passed |
| `git diff --check` | 0 | clean |

**Commits on this branch.** `aaa26d7` aligns the tabs with the API contracts;
`08d23ba` fixes the company form fields and drops dead fallbacks; `0c57f9d`
makes the UI load (async `setupSession`), serializes `AuthStore` reads, unwraps
API error messages and fixes the portal requirements 500; `9c93bac` gates row
actions and moves password change to the signed-in header.

**Browser verification.** A local uvicorn server was driven with real browser
sessions: login/logout, role-scoped tabs, prospect create/search/status, CSV
import, discovery enqueue, outreach approve/dispatch, every pipeline create and
transition (meeting, requirement approve, proposal approve, invoice pay →
verify → PAID, support ticket, renewal), job cancel/retry, admin company/user
invite/role/audit export, client portal tabs, portal support ticket, invitation
acceptance, password reset redemption, and password change on both surfaces.

**Known gaps.** The UI is intentionally thin over existing APIs. Browser
interaction is manual only; automated coverage is route/pytest level. Paths not
exercised in the browser: OS file-picker selection for CSV import (the form was
driven with a generated `File`), and the admin session/password-reset *link*
management screens, which remain API-only.

## 27. Phase 4 addendum — premium UI pass and two backend bugs it exposed

Branch `feat/phase4-web-ui`. **NOT PUSHED.**

**Layout.** The top-bar chrome was replaced with an app shell: a fixed sidebar
(`#tabs` is the nav list, so tab logic is unchanged), a sticky header
(`#page-title`, the surface switch, session chip, change-password, log out), and
a content column holding `#workspace`. Both surfaces share the shell. `[hidden]`
is enforced with `display: none !important`, because authored `display` rules
otherwise beat the UA sheet and "hidden" panels stayed on screen.

**Design system.** `app.css` owns the tokens (colour, spacing, type, radius,
shadow) plus panels, buttons, forms, tables, badges, KPI cards, health chip,
empty/skeleton states, pagination, toasts, dialogs and auth cards, with
breakpoints at 1080/860/640 and a reduced-motion block. Still zero CDN/build
dependencies: the pages are plain HTML plus ES modules.

**Feedback and safety.**
- `status()` writes to whichever banner is on screen: `#global-status` in the
  workspace or `#auth-status` on the sign-in/invite/reset screens. Sign-in
  errors previously rendered into a hidden node and were never seen.
- `notify()` = inline banner + toast, so a mutation's outcome survives the
  reload that follows it and stays visible after scrolling.
- `showError()` sends 401s to the sign-in screen only (the auth handler owns
  that message) and reports everything else with its HTTP status, adding a
  "Try again in N seconds" line when `Retry-After` is present.
- A rejected sign-in no longer claims the session expired: the client only
  broadcasts 401 when it actually sent a bearer token.
- `confirmAction()` replaces `window.confirm()` with a focus-trapped modal
  (backdrop, Escape, Cancel).
- `el()` wraps submit buttons and clicked actions in `busy()`, so a double
  click cannot fire a second request.
- Tab switches clear the banner; `loading()` never touches it.

**Tabs.** Overview (KPIs, health, pipeline stages, revenue), Prospects
(filter/search/create/CSV/discovery), Outreach (approve → dispatch, confirm
before dispatch), Pipeline (meetings, requirements, proposals, invoices,
tickets, renewals), Jobs (cursor pager; retry only for failed/dead_letter,
cancel only queued/running), Admin (companies inline editor, users, live
sessions with revoke, audit with CSV export). Rows offer only the actions the
API accepts for that row's state; the signed-in account's own row offers just
Unlock. Tabs are rebuilt on every sign-in, and the header title resets with
them so a previous session's title cannot linger.

**Backend bugs found by the browser pass (both pre-existing, both uncovered).**
- `MediaHouseStore.update_company` built `... WHERE id = ?` without binding the
  id, so *every* company update raised `sqlite3.ProgrammingError`. The new
  inline editor surfaced it. Fixed; `PUT /api/companies/{id}` now answers
  `409 company_exists` rather than a 500 when a rename collides on
  `(normalized_name, normalized_region)`.
- `MediaHouseStore.list_portal_outages` selected `outreach_drafts.*` while
  `_outage_row` reads `company_name`, so `/api/portal/outages` raised
  `IndexError` for any non-empty result. It now joins `prospects`/`companies`
  and filters on `p.company_id`.

New regression test: `test_update_company_persists_and_rejects_duplicate_name`
in `tests/test_api.py` (write reaches the named row, and a colliding rename is a
409). `tests/test_web_ui.py` was updated to the new markup and message routing.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `bun build .../app.js` | 0 | 9 modules, 57.10 KB |
| `bun build .../portal.js` | 0 | 3 modules, 21.73 KB |
| `.venv/bin/python -m pytest tests/test_web_ui.py -q` | 0 | 15 passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 312 passed, 51 skipped, 78 subtests passed |
| `git diff --check` | 0 | clean |

**Browser verification.** Real Chromium (Playwright) against a local uvicorn
server on a clean database, 43 assertions, all passing: sign-in rejected then
accepted, session chip, six sidebar tabs, KPI/health, prospect search
(empty state, then filtered), status update with toast and a banner that
survives the reload, draft approve exposing dispatch, meeting cancel (dismissed
dialog changes nothing; confirmed cancels), invoice pay → verify → PAID, jobs
pager, Admin self-row limited to Unlock with no role select, company inline
edit, audit CSV download, banner cleared on tab switch, forced 401 returning to
sign-in with an explanation, re-sign-in resetting the header, no horizontal
overflow at 390 px, and the portal's tabs/prospect/support ticket. Zero uncaught
errors; the only console entries are Chromium logging the two deliberate 401s.

**Known gaps.** The browser pass is a scripted local audit, not committed CI
coverage. CSV import stays covered at route level rather than through the OS
file picker, and admin session/password-reset *link* management remains
API-only.

## 28. Phase 4 addendum — CSV import, admin operability, reproducible browser audit

Branch `feat/phase4-web-ui`. **NOT PUSHED.**

**CSV import end to end.** The Prospects panel posts a real `multipart/form-data`
file to `POST /api/leads/import` from the page's own `<input type="file">`. The
endpoint returns counts, and the previous UI threw them away: it showed
"CSV import completed." and reloaded, so an operator could not tell what an
import changed. The panel now renders the returned counts as KPI cards in an
`#import-result` block under the form (`rows_read`, `companies_created`,
`companies_updated`, `prospects_created`, `prospects_updated`,
`source_evidence_added`), reports the row/prospect counts in the toast, and
reloads the prospects table so the imported companies are listed. The section
subtitle states the real constraint: import is limited to the install-wide
administrator, because it upserts companies (tenants).

**Admin operability.** Two flows that were API-only are now in the Admin tab,
built from the same primitives as the rest of the panel (`confirmAction`,
`api`, `notify`, `showError`, `busy` guarding via `el()`):

- *Live sessions* lists `GET /api/auth/sessions` and revokes through
  `POST /api/auth/sessions/{id}/revoke`. The table shows the owning account
  (`user_email`), creation and expiry times, and the network client
  (`ip · user_agent`). Revocation is confirmed and the table reloads from the
  server after the call.
- *Reset password* on a user row drives the documented two-step flow:
  `POST /api/auth/users/{id}/password-reset` returns a request id (not a
  credential), then `POST /api/auth/password-resets/{reset_id}/link` mints the
  single-use token. The UI composes the full URL `/app?reset=<token>` and shows
  it in a `#reset-link` box with a copy button and the expiry, rather than in a
  toast that would fade with the credential in it. The app consumes `?reset=`
  on load: it opens the reset screen with the token prefilled and the password
  field focused, so the minted link is usable as handed over.

Only an install-wide administrator can mint a link; a company-scoped admin gets
the API's 403 rendered through `showError` instead of a half-completed flow.

**Reproducible browser audit.** `scripts/browser_audit.py` is committed. One
command boots uvicorn against throwaway SQLite databases in a temp directory,
waits for `/api/health`, drives real Chromium through both surfaces, prints a
PASS/FAIL line per assertion, and exits non-zero if any assertion fails.

```bash
uv sync --group dev          # dev group; playwright is declared there
uv run --group dev playwright install chromium   # once per machine
uv run --group dev python scripts/browser_audit.py
```

Playwright is a declared dev dependency, so nothing has to be assumed
preinstalled. The script prints `No Chromium binary was found` with the install
command (or the `--chrome` / `MEDIA_HOUSE_CHROME` override) instead of a raw
Playwright traceback when no browser is available.

Options: `--base-url` (audit a running server instead of booting one),
`--chrome` / `MEDIA_HOUSE_CHROME` (override the binary; by default the newest
`~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome` is used),
`--headful`, `--keep` (keep the throwaway databases and print the path).

The audit covers 62 assertions: sign-in rejection and success, the six tabs,
overview KPIs and health, **CSV import through the real file input with the
returned counts and the imported rows checked in the table**, prospect search
empty/filtered states, a status update whose banner survives its reload, draft
approval exposing dispatch, meeting cancellation with the dialog dismissed then
confirmed, invoice pay → verify → PAID, the jobs pager, the Admin self-row
offering only Unlock, inline company editing, **revoking a live session from the
Admin table**, **minting a reset link and redeeming it in a fresh browser
context (including signing in with the new password)**, the audit CSV download,
the banner clearing on tab switch, a forced 401 returning to sign-in with an
explanation, the header resetting after re-sign-in, no horizontal overflow at
390 px, and the portal's tabs, prospect list and support ticket — plus no
unexpected console errors and no uncaught page errors.

One bug was caught only by reading a screenshot of the minted-link panel: the
reset action called `reload()` from a scope that does not define it, so the
link appeared and then an "reload is not defined" failure banner replaced the
toast. The callback is now passed in from the row renderer, and the audit
asserts that revoking and minting leave no error banner on screen.

Failure behaviour was verified, not assumed: with the import toast deliberately
broken, the run reported `FAIL import toast reports created prospects` and
exited 1 (`59/60 checks passed`).

Note found while seeding: `/api/jobs` lists `company_id IS NULL` for an
install-wide admin rather than every tenant's jobs, so the audit's job row is
queued by the owner. That is existing API behaviour, unchanged here.

**Verification (actual output).**

| Command | Exit | Result |
|---|---|---|
| `.venv/bin/python -m pytest tests/test_web_ui.py -q` | 0 | 21 passed |
| `.venv/bin/python -m pytest tests -q` | 0 | 319 passed, 51 skipped, 78 subtests passed |
| `uv run --with playwright python scripts/browser_audit.py` | 0 | 62/62 checks passed |
| same script with one assertion deliberately broken | 1 | `FAIL import toast reports created prospects`, exit 1 |
| `git diff --check` | 0 | clean |

New pytest coverage: `test_csv_import_reports_counts_and_rerenders_the_list`,
`test_admin_can_list_and_revoke_sessions_from_the_ui`,
`test_admin_can_mint_a_password_reset_link_from_the_ui`,
`test_reset_links_open_the_reset_screen_with_the_token_filled`,
`test_browser_audit_script_is_committed_and_self_contained`,
`test_reset_link_action_reloads_through_its_caller`, and the API-level
`test_admin_ui_flows_revoke_sessions_and_mint_reset_links`.

## 29. CI gate — the browser audit runs on every push

Branch `feat/phase4-web-ui`, pushed to `origin` (no pull request opened). HEAD
contains the Phase 4 UI work, the committed browser audit, and the CI gate.

**What CI runs.** `.github/workflows/ci.yml` fires on every push, on any branch
(it used to fire only for `main`), plus pull requests targeting `main`. On
`ubuntu-latest` with Python 3.12 and `uv` pinned to 0.13.0 it runs, in order:

1. `uv sync --frozen --group dev` — the locked environment including the dev
   group, which is where `pytest` and `playwright` are declared.
2. `uv run --group dev playwright install --with-deps chromium` — the browser
   plus the shared libraries headless Chromium needs.
3. `python -m compileall -q media_house media_house_api tests scripts`.
4. `python -m pytest tests -q` — the full suite.
5. `media-house discover import tests/fixtures/discovery_synthetic.json` — the
   offline discovery path.
6. `python scripts/browser_audit.py` — boots its own API against throwaway
   databases, drives Chromium through `/app` and `/portal`, and exits non-zero
   if any assertion fails.

Steps 4 and 6 are the gate: neither uses `continue-on-error`, so their exit
status fails the job.

**Playwright is declared, not assumed.** It lives in `[dependency-groups] dev`
with `uv.lock` regenerated, so `uv sync --locked --group dev` installs it on a
bare runner. `scripts/browser_audit.py` resolves the browser from
`PLAYWRIGHT_BROWSERS_PATH` when set, then from Playwright's Linux default
(`~/.cache/ms-playwright`), and accepts both the `chrome-linux/chrome` and the
newer `chrome-linux64/chrome` layouts. When no browser exists it prints the
install command instead of a Playwright traceback.
`test_audit_resolves_chromium_from_playwright_browsers_path` covers the
resolution.

**Node runtime.** The first run passed but annotated `actions/checkout@v4`,
`actions/setup-python@v5` and `astral-sh/setup-uv@v3` for forcing Node 20 onto
Node 24. They are now `checkout@v5`, `setup-python@v6` and `setup-uv@v7`, all
of which declare `using: node24` and keep the inputs the workflow passes.

**Verification.**

| Check | Result |
| --- | --- |
| Actions run 47427654570 (`d3fb169`) | success, 2m48s, Node 20 annotations |
| Actions run 47428835556 (`928dc57`) | success, no annotations |
| `Full pytest suite` in CI | 320 passed, 51 skipped, 78 subtests |
| `Browser audit` in CI | 62/62 checks, `chromium-1255` from the runner cache |
| audit against a freshly downloaded `chromium-1255`, empty `HOME` | 62/62, exit 0 |
| `git diff --check` | clean |

Reproduce the job locally:

```bash
uv sync --locked --group dev
uv run --group dev playwright install chromium   # once per machine
uv run --group dev python -m pytest tests -q
uv run --group dev python scripts/browser_audit.py
```

`uv run --group dev` is how the workflow invokes everything; plain
`.venv/bin/python` gives the same result once the sync has run.
