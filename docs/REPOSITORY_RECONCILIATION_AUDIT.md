# Repository Reconciliation Audit — Media House

**Prepared:** 2026-10-28 (after a fresh, read-only re-inspection of both repositories).
**Scope:** two local working trees — Repository A (`/home/nazarax/Media House`) and Repository B (`/home/nazarax/media-house`).
**Rules followed:** no destructive git operations (no reset/clean/stash/checkout/restore), no writes to the opposite repository, no dependency installation, no implementation changes. This phase is read-only audit + documentation only.

---

## 1. Executive summary

Repository **B** (`/home/nazarax/media-house`, branch `main`, HEAD `df387abc6191db3469706fc934c3ae6543f0b3a3`) is the later, richer checkpoint and is the recommended canonical repository. It carries the FastAPI API, the identity/Authentication layer, RBAC (admin/operator/viewer), company-scoped client portal, SQLite backup/restore store methods, CI, structured logging, retention and paid-pilot documentation, and a committed "Phase 6 save-and-verify" checkpoint.

Repository **A** (`/home/nazarax/Media House`, branch `fix/release-readiness-20261023`, HEAD `cf1b945a65c33c580388b4e66dad6f2a47f5a5ab`) is the earlier single-operator local milestone: the lead-discovery + revenue-engine CLI, a large collection of agent-tooling files (`tools/agency-agents`, `.opencode` agents/skills, `.worktrees`, bundle) and several useful pieces of work (delivery/workflow state machine, requirements capture/approval, delivery-workflow tests) that exist **only as untracked files** on this branch. A has no API, no authentication, and no tenant isolation.

Both repositories share a common ancestor (`73170939f89caf29be4b49fb5e61f8edc4da75a7`), and A's history also contains B's upstream commit `7317093` as an ancestor — but neither HEAD is an ancestor of the other, so the two diverged from that common base and were developed in parallel. This means **a naive `git merge` / `git pull` between the two is not a safe integration strategy**; the intended route is a reviewed, non-destructive adoption of B as canonical with A's useful capabilities ported in small, gate-reviewed patches.

The objective (safe, usable first-customer workflow) can be reached from B's current state with a focused set of high-value additions: production-config wiring, API-level backup/restore, audit-event identity, complete tenant scoping, and a completed test suite. A's value (local discovery, requirements/approval states, delivery state machine, delivery-workflow tests) is portable and should be absorbed into B's `media_house` package in reviewable commits.

---

## 2. Verified state of both repositories

### Repository A — `/home/nazarax/Media House`

| Item | Value (freshly verified) |
|---|---|
| Branch | `fix/release-readiness-20261023` |
| HEAD | `cf1b945a65c33c580388b4e66dad6f2a47f5a5ab` (tracks `origin/fix/release-readiness-20261023`) |
| Modified (6) | `Dockerfile`, `README.md`, `docs/COMPLETION_CHECKLIST.md`, `media_house/__init__.py`, `media_house/cli.py`, `media_house/store.py` |
| Untracked (8) | `media_house/operations.py`, `media_house/workflow.py`, `media_house/requirements.py`, `tests/test_delivery_workflow.py`, `.worktrees/`, `FETCH_HEAD`, `media-house-integration-1541ef82.bundle`, `opencode.jsonc` |
| Linked worktrees | 5 total: main repo, `auth-tenant-foundation-20261023` (33afc6b), `checkpoint-finder-hardening-20261015` (5e78cc2), `integration/from-origin-main-20261015` (1541ef8), `.claude/worktrees/competent-greider-39b0b7` (7a81557), and `.worktrees/trusted-auth-provisioning-20261024` (3b8ab0e) |
| Python | `3.11.13` (pyproject `requires-python = "==3.11.*"`) |
| Test suite | `unittest discover -s tests` → **229 tests, exit 0, OK** (25 s, clean) |
| Core package | `media_house/` = cli, discovery/{config,errors,files,integration,overpass}, errors, finder/{core,errors,linux_storage}, `__init__`, normalization, scoring, store (3,585 lines), timeutil, **operations (untracked)**, **requirements (untracked)**, **workflow (untracked)** |
| Entry | `media_house.cli:main` (argparse). Includes `db-backup`/`db-restore` (via `operations.py`), `health`, `discover` (plan/run/import), `finder` (classify/import) |
| Delivery contract | `operations.py`: `backup_database`, `database_health`, `restore_database` — uses `sqlite3.backup` with `integrity_check`, `foreign_key_check`, and schema-version guard before copying |
| Auth/tenant | **None.** `docs/SECURITY_ARCHITECTURE.md` classifies this as a "single-operator, local SQLite milestone"; `audit_events.actor` is free text. |

### Repository B — `/home/nazarax/media-house`

| Item | Value (freshly verified) |
|---|---|
| Branch | `main` |
| HEAD | `df387abc6191db3469706fc934c3ae6543f0b3a3` ("checkpoint: Phase 6 save-and-verify") |
| Working tree | Clean (no modified, no untracked) |
| Linked worktrees | None |
| Bundle / FETCH_HEAD | None present |
| Python | `3.12.3` (uv venv, `requires-python >=3.12,<3.13`) |
| Test suite | `pytest tests/test_api.py` + `unittest discover`: **139 collected → 87 passed, 51 skipped, 1 hanging test** (see Phase 5) |
| Core package | `media_house/` = cli, discovery/{config,errors,files,integration,overpass}, errors, finder/{core,errors}, `__init__`, normalization, scoring, store (2,316 lines), timeutil. **No** `operations.py`, `workflow.py`, `requirements.py`, `test_delivery_workflow.py` |
| API package | `media_house_api/` = config (Settings + `validate_prod_settings`), db (`AuthStore` — users/sessions), deps (`get_current_user`, `role_required`, `operator_only`, `admin_only`, `viewer_or_above`), exceptions, logging, main (`create_app`, `create_app_for_prod`, `main`), models/schemas (Pydantic), security (PBKDF2-SHA256, tokens, roles), `routers/` (14: analytics, audit, auth, business, client_requirements, companies, health, invoices, leads_import, outreach, portal, proposals, prospects, renewals, root, support) |
| Entry | `media_house_api.main:create_app` via `uvicorn.run(create_app, factory=True, host=127.0.0.1, port=8000)`; also `media_house.cli:main` |
| Backup/restore | Store-level `MediaHouseStore.backup(path)` and `restore(source, destination, validate=True)` methods exist; **no CLI command and no API endpoint yet** (per `docs/SESSION_HANDOFF.md`) |
| Auth/tenant | Yes. `AuthStore` (separate SQLite file), PBKDF2-SHA256 (260k iterations, 16-byte salt, HMAC compare), opaque DB-backed sessions (7-day TTL), roles admin/operator/viewer, `company_id` on users, company-scoped client portal |
| Docs | `DATA_RETENTION.md`, `PAID_PILOT_PLAN.md`, `SESSION_HANDOFF.md`, `AGENCY_AGENTS_GUIDE.md`, `BASELINE_AUDIT.md`, `FINDER_LINUX_SAFETY.md` |
| CI | `.github/workflows/ci.yml` (compile check, pytest `test_api.py`, `unittest discover`, offline discovery) |

### Common ancestry

- Merge base of `cf1b945` (A HEAD) and `df387ab` (B HEAD) = `73170939f89caf29be4b49fb5e61f8edc4da75a7` (B's root commit).
- `git merge-base --is-ancestor`: A HEAD is **not** an ancestor of B; B HEAD is **not** an ancestor of A. They diverged; neither subsumes the other.

---

## 3. Architecture map for each repository

### Repository A — local lead-discovery / revenue engine

```
/home/nazarax/Media House
├── Dockerfile, pyproject.toml, README.md, docs/
├── media_house/                      # core CLI + local store (Python 3.11)
│   ├── cli.py                        # ~30 subcommands, single-operator
│   ├── discovery/                    # Overpass OSM lead-discovery adapter (opt-in)
│   ├── finder/                       # "First Customer Finder" saved-input classifier/import
│   ├── store.py                      # SQLite store (companies, prospects, source_evidence,
│   ├── operations.py  (untracked)    # backup_database / database_health / restore_database (sqlite3.backup + integrity checks)
│   ├── requirements.py (untracked)   # requirements capture, hashing, approval metadata
│   ├── workflow.py   (untracked)     # status enums + transition tables (proposal/contract/project/invoice/support/renewal)
│   └── tests/                        # CLI + store + delivery-workflow tests
├── tools/agency-agents/              # large agent pack (separate git repo)
├── .opencode/agents + skills         # agent definitions / git & bundle skills
├── .worktrees/ (5 linked worktrees) + media-house-integration-1541ef82.bundle (snapshot of integration/from-origin-main-20261015)
└── docs/SECURITY_ARCHITECTURE.md     # single-operator, non-tenant
```

**Flows (A):** CSV/JSON lead import → dedup → scoring → outreach draft → human approval (`send_performed=0`) → requirements capture/export (hash, approval) → proposal/contract/order/payment/renewal state machine → SQLite backup/restore (`db-backup`/`db-restore` CLI). Discovery is offline-planned / network-only with explicit `--confirm-network`.

### Repository B — modular monolith with FastAPI API

```
/home/nazarax/media-house
├── pyproject.toml (>=3.12,<3.13; fastapi, uvicorn, pydantic, multipart; dev: pytest, httpx)
├── Dockerfile, README.md, docs/
├── media_house/                      # core SQLite store (Python 3.12)
│   ├── store.py                      # companies, prospects, source_evidence, outreach_drafts,
│   │                                 # proposals, invoices, support_tickets, renewals, audit_events
│   │                                 # + store.backup(path) / store.restore(source, destination)
│   └── cli.py                        # core commands (no db-backup/db-restore CLI yet)
└── media_house_api/                  # FastAPI app
    ├── config.py                     # Settings, validate_prod_settings (dev-warn, not wired to main)
    ├── main.py                       # create_app / create_app_for_prod / main (uvicorn factory)
    ├── db.py                         # AuthStore (users, sessions), PBKDF2 + token issuance
    ├── deps.py                       # get_current_user, role_required, operator_only, admin_only, viewer_or_above
    ├── security.py                   # hash_password (PBKDF2-SHA256), new_token, expires_at, role checks
    ├── models/schemas.py             # Request/Response models incl. ClientRequirements, Proposal, Invoice, Audit
    ├── routers/                      # auth (login/register/revoke), portal (client-scoped read-only),
    │                                 # proposals, client_requirements (draft→ready→approve→approved),
    │                                 # invoices/payments, outreach drafts, analytics, support, renewals, ...
    └── tests/                        # test_api.py (13 new), plus legacy discovery/finder/revenue tests
```

**Flows (B):** Auth → operator login → company-scoped CRM (companies → prospects → source evidence → outreach drafts) → human-approved proposals → invoices → payments. Client portal returns read-only, party-scoped views. Audit events are written by the `audit` router. Backup/restore exist at store level (synthetic drill); API endpoints and CLI commands are pending.

---

## 4. Comparison matrix

| Capability / component | Repository A | Repository B | Evidence (paths) | Differences / conflicts | Data/security risk | Recommended disposition |
|---|---|---|---|---|---|---|
| Core store (`media_house/store.py`) | 3,585 L, SCHEMA_VERSION=2, richer persistence (export, bundle); **no store.backup/restore methods** | 2,316 L, SCHEMA_VERSION present (verify); `backup()` + `restore()` methods | A: store.py; B: store.py | Different sizes/features; A has richer persistence, B has backup/restore | A lacks a tested restore; B restore has a self-backup hang (test) | Adopt B's store.py, port A's useful persistence methods |
| Backup/restore (store + CLI) | `operations.py` (untracked): `backup_database`/`restore_database` with integrity + schema checks; CLI `db-backup`/`db-restore` | Store-level `backup()`/`restore()` only; **no CLI/API** | A: operations.py; B: store.py + SESSION_HANDOFF | Equivalent concept, different signatures | B CLI has no restore command yet | Adopt B's store methods; port A's CLI commands + hardening |
| Auth & RBAC | None | admin/operator/viewer; PBKDF2; sessions | B: media_house_api/{db,security,deps} | A has no auth at all | A cannot serve multi-client data | B is the auth foundation; harden & finish |
| Tenant isolation | None (`audit_events.actor` free text) | company_id on users; client-scoped portal & proposal create | B: routers/portal.py, routers/proposals.py, tests/test_api.py | List-proposals uses `company_id=None` (no store-level tenant filter on proposals) | Cross-tenant proposal enumeration not ruled out | Add store-level tenant filter on proposals list + negative tests |
| Audit events | free-text `actor`, no tenant/user/request id | `AuditOut` has `actor: str`, no `tenant_id`/`user_id`; store-level schema not verified by tests | B: routers/audit.py, models/schemas.py | Schema gap confirmed at API surface | Audit identity insufficient for production | Complete actor = authenticated principal + tenant_id |
| Requirements capture/approval | `requirements.py` (untracked) + CLI `requirements-{capture,list,show,export,approve}` | `client_requirements` router + `ClientRequirementsCreate` schema | A: requirements.py; B: routers/client_requirements.py | Same domain, separate implementations | Conflicting field/value domains | Port A's validation + B's lifecycle into B in a reviewed way |
| Delivery state machine | `workflow.py` (untracked) + delivery-workflow tests | `workflow.py` NOT in B media_house; proposals/invoices have their own status enums | A: workflow.py; B: store.py | Status enum sets overlap but are not shared | Risk of inconsistent transitions if merged blindly | Port A's transitions into B as reference | 
| Delivery workflow tests | `tests/test_delivery_workflow.py` (untracked) | Not present | A: tests/test_delivery_workflow.py | A-only (untracked) | None | Port with parity tests |
| Client portal | None | Read-only, party-scoped, operator/admin scoped | B: routers/portal.py | Mature | None | Keep |
| Discovery (Overpass) | Full adapter (config, integration, overpass, caching) | Same adapter present | A & B media_house/discovery/ | Same files | None | Keep (network is opt-in) |
| First Customer Finder | Full classifier/import | Same (finder/{core,errors,linux_storage}) | A & B media_house/finder/ | Same files | None | Keep |
| API package / web UI | None | 14 routers, Pydantic schemas, secure password/token layer | B: media_house_api/ | Fresh | None | Keep |
| CI | None | `.github/workflows/ci.yml` | B: .github/workflows/ci.yml | Fresh | None | Keep |
| Structured logging | None | `media_house_api/logging.py` | B: media_house_api/logging.py | Fresh | None | Keep |
| Retention / pilot docs | None | `DATA_RETENTION.md`, `PAID_PILOT_PLAN.md` | B: docs/ | Fresh | None | Keep (founder decisions pending) |
| Meta-tooling repo | `tools/agency-agents/`, `.opencode/`, `.worktrees`, bundle, `opencode.jsonc` | None | A: see above | A's tooling is unrelated to the media-house deliverable; sprawling | None (do not carry into B) | Leave in A; exclude from any merge into B |
| Python / lockfile | ==3.11.* (uv.lock) | >=3.12,<3.13 (uv.lock) | both pyproject.toml | Different runtime targets | Must not mix venvs | Separate environments until re-platforming decided |

---

## 5. Security and correctness findings

Findings use the requested classes: **Verified blocker**, **Likely blocker — needs reproduction**, **Improvement**, **Not yet assessed**.

### Verified blockers

**S-1 — Production-config safeguard is bypassed at the runtime entrypoint (Verified).**
File: `media_house_api/main.py`, `main()`. `uvicorn.run(create_app, ...)` calls `create_app`, **not** `create_app_for_prod`. `create_app_for_prod()` calls `validate_prod_settings()` but is never used by the server entry point.
- Effect: in production, the dev defaults are accepted: `secret_key="dev-only-change-me-before-prod"`, `cors_origins="*"`, and `admin_password` unset (a random admin password is then auto-generated and printed to stderr). The fail-fast guards in `validate_prod_settings` exist but are not on the hot path.
- Evidence: `main.py:110-124` (`create_app_for_prod`) vs `main.py:142-145` (`main`). Production users starting the container with defaults will get a dev-configured server.
- **Resolved in P10D:** `main()` now runs `create_app_for_prod` as the uvicorn factory, and that factory builds the app from the validated production settings instead of the loaded defaults, so the guards are on the runtime path.
- **Updated:** the systemd units now start the API through `create_app_for_prod` and the worker through `worker --production`, so the guards are on the path this install actually takes. The factory is covered by tests in `tests/test_operational_artifacts.py`, which build the app through it from a production environment. Those tests also record why the old `_production_settings` helper was wrong: it rebuilt a partial `Settings` and silently dropped the webhook secrets, the job and backup paths, and the SMTP settings, so validation rejected a correct install and outreach would have run in `dry_run`. `load_production_settings()` now changes only `production_mode`.

**S-2 — Audit identity is caller-supplied and schema-incomplete (Verified at API surface; store-level audit_events schema not verified).**
File: `media_house_api/routers/audit.py`; `models/schemas.py` (`AuditOut`). `AuditOut` exposes `actor: str` (free text) with **no** `actor_id` (authenticated user id), `tenant_id`, or `request_id`.
- The documented target (per `docs/SECURITY_ARCHITECTURE.md`) requires `actor_principal_id`, `tenant_id`, `request_id`, etc. The current schema is not a production audit ledger.
- Whether the store writes the caller-supplied actor rather than an authenticated principal is not covered by any test.
- Class: **Not yet assessed** (store-level detail) / **Improvement** (API surface). Nearest completed-related evidence: `SessionHandoff.md` lists audit events as "actor, timestamp, target, outcome".

### Likely blockers — needs reproduction

**S-3 — Cross-tenant enumeration of proposals is not ruled out at the store level.**
File: `media_house_api/routers/proposals.py`, `list_proposals()` passes `company_id=None` to `store.list_prospects(...)`. The portal router enforces party scoping (`_require_client_scope`), but `list_proposals` has no per-tenant filter at the router or store level.
- Existing cross-tenant tests only check *creation* (`test_proposal_cross_tenant_negative`), not listing.
- Class: **Likely blocker — needs reproduction** (run an operator login, create two companies, and list proposals as the other operator).

**S-4 — B's store `backup()`/`restore()` hang on the self-backup used by a committed test.**
File: `media_house/store.py` (`backup` at line 2237, `restore` at 2260). `test_store_restore_refuses_overwrite` calls `store.backup(src)` where `src` **is the store's own database file** (self-backup), which hangs deterministically (3/3 runs, `timeout 15`, exit 124) in this environment.
- Root cause: backing up a database onto its own file via `sqlite3.Connection.backup()` is unsupported (overlapping source/destination handles). Related: `test_store_restore_missing_source` does not invoke backup, so it never hits this path.
- Class: **Likely blocker — needs reproduction** (deterministic in this environment). The fix is a test defect (backup to a separate temp file), not a store API change, but the store's `backup(path)` does not guard source==destination.

### Improvements

**S-5 — CORS wildcard is active by default.** `config.py` defaults `cors_origins="*"` and `main.py` mounts `CORSMiddleware` with it directly. `validate_prod_settings` rejects it only on the `create_app_for_prod` path. Dev-only but enabled by default. **Improvement** (hardening).

**S-6 — Session revocation is per-user, not per-session.** `DELETE /auth/revoke` calls `delete_sessions_for_user` (revokes all sessions for the user). There is no per-token logout. **Improvement** (it also revokes every device session for one user).

**S-7 — Audit events schema extrapolation.** `AuditOut` lacks `tenant_id`/`actor_id`; retention policy is documented as "draft for founder decision" (`docs/DATA_RETENTION.md`) and no retention job exists. **Improvement**.

**S-8 — A's `operations.py` backup/restore is more validated than B's store methods.** A's `database_health` checks `integrity_check` + `foreign_key_check` + `schema_version == 2` before copying; B's `backup()`/`restore()` perform a raw online backup and reconnect without a post-restore integrity/schema check. When B's store methods are completed into CLI/API, B's methods should be hardened along the lines of A's `operations.py` (this is a genuine synergy, not a conflict).

**S-9 — Password reset is tenant-scoped and revokes sessions (verified, resolved).** `POST /auth/reset-password` is admin-only and resolves the target by email. A company-scoped administrator may only reset users in its own company; any other target is rejected with the same `404 not_found` / `User not found` response as an address that does not exist, so the endpoint cannot be used to probe whether another tenant's email is registered. For the same reason the company-less bootstrap account `admin@local` stays reachable only by an unscoped administrator and is likewise indistinguishable from an unknown address. The password change and the session revocation are one transaction (`UPDATE users SET password_hash = ?, updated_at = ?` plus `DELETE FROM sessions WHERE user_id = ?`), so all of the target's sessions are invalidated, including the target's own current one; the caller's session survives because it belongs to a different user. The row's `updated_at` now reflects the reset, matching what `AuthStore` writes on role updates.

**S-10 — Auth administration rules and audit coverage.** Admin rights are install-wide, and so is account creation: `POST /auth/register` only lets an **unscoped** (company-less) administrator create users. Any company-scoped administrator receives `403 insufficient_role` for every registration, before the email or `company_id` is inspected, because a distinct `409 user_exists` (or any existence-dependent response) would let a tenant administrator probe whether an address exists in another tenant; an opaque response would still be detectable by registering and then signing in. Install-wide administrators can also provision `operator`/`viewer` accounts directly with `company_id`, and a nonexistent `company_id` is still rejected with `400`.

**Invitations (phase 1).** Tenant admins provision through invitations instead of `register`. `POST /auth/invitations` (admin only) accepts `email`, `name`, `role` (`operator`/`viewer` only) and, for an install-wide admin, `company_id`; a scoped admin is forced to its own company. The response is always `202 {"status": "invited"}`: creation performs no user lookup and returns no token, so it cannot confirm whether an address exists. `GET /auth/invitations` lists invitations with the same company scoping as `GET /auth/users`. Because no email provider is integrated yet, delivery is manual: `POST /auth/invitations/{id}/link` is restricted to the install-wide administrator, rotates the token (invalidating any previous link) and returns it once with a 7-day expiry; a scoped admin cannot obtain a link, so it cannot redeem its own invitation and observe creation. `POST /auth/invitations/{token}/accept` is public, takes only a password, and creates the account using the role and `company_id` stored on the invitation row. Tokens are stored as SHA-256 digests in the new auth-database `invitations` table; acceptance is single-use and any failure (invalid, used, revoked, expired, or address already registered) returns the same `400 invalid_invitation`. Creation, link issuance, acceptance and revocation write `invitation_created`, `invitation_link_issued`, `invitation_accepted` and `invitation_revoked` audit events under the same best-effort `X-Audit-Recorded` policy. A partial unique index holds one pending invitation per (`company_id`, `email`); re-inviting the same address refreshes that row (name, role and expiry replaced, token cleared), so any earlier link stops working, while accepted and revoked rows remain as history. `DELETE /auth/invitations/{id}` revokes a pending invitation in the caller's company, invalidates its link immediately, and returns `404` for accepted, already-revoked or other-tenant invitations. Session bearer tokens are stored only as SHA-256 digests in `sessions.token`; the raw token is returned once at sign-in and auth files written by earlier builds are hashed in place on first open, guarded by `PRAGMA user_version`. Password reset links are admin-issued and manually delivered: `POST /auth/users/{id}/password-reset` (admin only, scoped to the caller's company, `202` with the request id but no token) opens the single pending request for a user, `POST /auth/password-resets/{id}/link` (install-wide admin only) rotates and returns a single-use 24-hour token, and `POST /auth/password-resets/{token}/accept` (public) sets the new password and deletes every session for the user in one transaction; invalid, used and expired links return the same `400 invalid_reset`. These steps write `password_reset_requested`, `password_reset_link_issued` and `password_reset_completed` audit events with the acting admin and target identifiers in `metadata`. Every path that sets a password (registration, invitation acceptance, reset-link acceptance and the direct admin reset) requires 8 to 128 characters and at least one non-whitespace character, answering `400 invalid_password` otherwise (whitespace around real characters is allowed); sign-in is exempt so pre-policy accounts keep working, and a rejected accept attempt does not consume the token. Administrators can also manage accounts: `POST /auth/users/{id}/deactivate` sets `users.deactivated_at`, deletes every session, and makes sign-in fail with the ordinary `401 invalid_credentials`; `POST /auth/users/{id}/reactivate` restores sign-in; `PATCH /auth/users/{id}/role` sets `admin`/`operator`/`viewer` and applies on the next request because the role is read from the account row. These endpoints are company-scoped (another tenant's id returns the same `404 user_not_found` as an unknown one), refuse changes to the caller's own account (`400 cannot_modify_self`), and a scoped administrator may not grant `admin` (`403 insufficient_role`, matching invitations). They write `user_deactivated`, `user_reactivated` and `user_role_changed` audit events (the last with `previous_role` and `role`), and older auth files gain the `users.deactivated_at` column on open. Direct resets write `password_reset`; successful registrations write `user_created`. Both carry the acting administrator in `actor` and put target identifiers in `metadata` (`actor_id`, `target_email`, `company_id`, plus `role` for registration and `target_user_id` for resets), because `audit_events` has no dedicated tenant/actor columns. The auth database and the CRM database are separate SQLite files, so the audit insert is **not** part of the same transaction as the user or credential change; it runs after the auth commit and is best-effort. If the audit insert fails, the API logs an ERROR with actor/action/object and returns the already-committed result (`201` for registration, `204` for reset) with `X-Audit-Recorded: false`; a successful audit sets the header to `true`. The account or password change is therefore never misreported as failed, and the audit gap is never silent.

### Not yet assessed (specific, attributable)

- B's `audit_events` table columns (does it have `tenant_id`/`user_id`?). Verify by reading the schema near `audit_events` in B's `store.py` and comparing with A's `audit_events` (`actor` only).
- A's `store.py` audit-write behavior (which operations call `audit_events` and with what `actor` value).

---

## 6. Test evidence and limitations

### Environment inspected (before running anything)

- Repo A: `.venv` = Python `3.11.13` (uv). No `pytest`/`httpx` installed in that venv (only the `media-house` console script). Ran A's stdlib `unittest` suite with system Python `3.11.17` → **229 tests, exit 0, OK** in ~25 s.
- Repo B: `.venv` = Python `3.12.3` (uv), with `fastapi`, `httpx`, `pytest` installed. `media-house` console script installed.

### Repository B test runs (command + result)

| Command | Result |
|---|---|
| `cd /home/nazarax/media-house && .venv/bin/python -m pytest tests/test_api.py -q` | Timed out (exit 124). 23 tests collected; 22 pass quickly; **`test_store_restore_refuses_overwrite` hangs** (3/3 deterministic) |
| Individual passing tests (e.g. `test_health`, `test_store_backup_and_restore`, `test_store_restore_missing_source`, `test_production_config_safeguards`, `test_proposal_cross_tenant_negative`, `test_portal_views_are_party_scoped`, `test_requirements_approval_gate`) | **All pass** (0.6–1.2 s each, exit 0) |
| `pytest tests/test_discovery.py -q` | **46 passed, 54 subtests, 1.4 s** |
| `pytest tests/test_finder_linux_storage.py -q` | **22 skipped** |
| `pytest tests/test_first_customer_finder.py -q` | **1 passed, 29 skipped** |
| `pytest tests/test_revenue_engine.py -q` | **14 passed, 5 subtests** |
| `pytest tests/test_revenue_workflow.py -q` | **4 passed** |

**Full-suite totals (139 collected):** 87 passed, 51 skipped, 1 hanging test (`test_store_restore_refuses_overwrite`).

### Contradiction to note

`docs/SESSION_HANDOFF.md` claims pytest `test_api.py` = **"23 passed, exit 0"** and `unittest discover` = **"139 test cases"**. The "139 test cases" number matches the current total I measured, but the **"23 passed, exit 0" is not reproducible in this environment** — the committed `test_store_restore_refuses_overwrite` hangs. The SESSION_HANDOFF also records an earlier **stale** "83 OK, 2 skips" figure; that is not the current suite. **Do not cite "23 passed" as the current result.**

### Limitations

- A's dev env has no `pytest`/`httpx`; I ran A's stdlib tests only (their CLI/store/requirements tests are unittest-based). A's `tests/test_delivery_workflow.py` is untracked and was included in that run (229 OK).
- No live discovery, real customer data, outbound messaging, or production databases were used anywhere.
- B's API-level test suite is the only committed "vertical" test suite; A has no API/tenant tests (correct, since A has none).

---

## 7. Canonical-repository recommendation

**Recommendation: Repository B is canonical (Option B).**

Reasoning:
1. **B is the committed Phase 6 checkpoint** (`df387ab`) with the API, identity, RBAC, tenant-scoped portal, backup/restore store methods, CI, logging, retention and pilot documentation — all the building blocks for a first-customer workflow.
2. **A is the older local milestone** and, critically, its most valuable "upgraded" work (delivery workflow, requirements capture/approval, delivery-workflow tests) is **uncommitted** (untracked). Relying on A as canonical would freeze the repository on an unfinished branch with a large untracked pile.
3. The two repositories **diverged** from a common ancestor and neither subsumes the other; a blind merge would produce conflicts, stale duplicate implementations, and a merged tree that mixes A's single-operator actor model into B's authenticated multi-tenant layer.
4. B is internally consistent (FastAPI + AuthStore + tenant scoping + tests + CI) and clean; A is a mixture of committed local-work + uncommitted work + external tooling.

**Valuable work in A that must be absorbed into B:** the delivery/workflow state machine (`workflow.py`), requirements capture/validation/approval (`requirements.py`), `test_delivery_workflow.py`, the rich `operations.py` backup/restore (to harden B's `store.backup/restore`), and the Finder/discovery integration. **The meta-tooling (`tools/agency-agents`, `.opencode`, `.worktrees`, bundle, `opencode.jsonc`) stays in A and is excluded from B.**

**Risks of combining:** mixing A's and B's `media_house/store.py` implementations, duplicating `requirements.py`, and importing A's untracked delivery-workflow code into B's cleaner API layer. Mitigation: adopt B, then port A's pieces as small, gate-reviewed patches.

---

## 8. Non-destructive reconciliation plan (do not execute in this phase)

Stages, each fully reviewable. No implementation changes are made in this session.

| Stage | Proposed source → destination | Compatibility issues | Test gate | Rollback |
|---|---|---|---|---|
| 1. Adopt B as canonical layout | Branch off B at `df387ab`; keep B as the single living repo | None (B is clean) | `git status` clean on checkout | Revert the branch |
| 2. Finish B's production entrypoint | B `main.py` → wire `create_app_for_prod` into `main()` + bind to env | Must not break `create_app` dev path | CI compile + `create_app_for_prod` safeguard tests | Revert `main.py` |
| 3. Fix B's test self-backup | `tests/test_api.py::test_store_restore_refuses_overwrite` → backup to a separate temp file | Test must still assert "refusing to overwrite" | Revert test; suite green | Revert the test change |
| 4. Store-level tenant scoping on proposals | B `store.list_proposals` → filter by caller's tenant; router rejects cross-tenant listing | Must preserve operator cross-tenant reads only with explicit scope | New tests (approve as cross-tenant operator, expect 400 on list) | Revert |
| 5. Complete audit identity | B `audit_events` schema + `Audit` router → `actor_id` (authenticated user) + `tenant_id` + `request_id` | API contract change; all audit tests must still pass | New tests for audit identity + tenant scoping | Revert |
| 6. Restore hardening | B `store.backup/restore` → pre-check integrity/schema (mirror A's `operations.py`) | Must not regress B's existing drill tests | Existing `test_store_backup_and_restore` + new `database_health`-equivalent in `test_restore` | Revert |
| 7. Deliverables | Close B's gaps: API-level backup/restore endpoints, CLI `db-backup`/`db-restore`, retention/export/delete endpoints (behind founder decisions) | Depends on stages 1–6 | Full B suite green + manual curl smoke | Revert stage |
| 8. Absorb A's useful work into B | `operations.py`, `requirements.py`, `workflow.py`, `test_delivery_workflow.py` → port into B as reviewable commits | A's untracked files are not in any branch; re-create from A's working tree into a scratch branch first | A's existing 229-test suite must remain green after port | `git revert`/`git checkout --` the port |

**Rollback principle:** every stage is a small, reviewed commit/rollback on the adopted branch; the prior state is always restorable via `git reflog` + new branch.

---

## 9. Prioritized completion roadmap

### Stage 1 — Repository integrity and reproducible setup
- Deliverable: canonical B branch, clean tree, pinned Python `>=3.12,<3.13`, `uv.lock` locked, CI green.
- Dependencies: B's `.venv` (already populated).
- Acceptance: `git status` clean at `df387ab`; CI matrix passes.
- Automated tests: CI `uv run python -m compileall` + `unittest discover`.
- Manual verification: fresh clone + `uv sync --frozen` + `uv run media-house --help`.
- Security/data risk: none.
- Complexity: small.

### Stage 2 — Security and tenant isolation
- Deliverable: wired production config (`main()` uses `create_app_for_prod`); per-session logout; `audit_events` with `actor_id` + `tenant_id` + `request_id` + authenticated principal.
- Dependencies: Stage 1; B's store `audit_events` schema.
- Acceptance: `validate_prod_settings` block dev defaults; `list_proposals` and lists filter by tenant; audit list shows actor_id/tenant/request_id.
- Automated tests: new tests for the above + regression.
- Manual verification: run API against a scratch DB; login as two tenants; verify cross-tenant listing is denied.
- Security/data risk: tenant isolation is a release gate; audit identity must be authenticated before any customer-facing audit claim.
- Complexity: medium.

### Stage 3 — Lead discovery, verification and deduplication
- Deliverable: keep B's existing discovery (Overpass opt-in) + Finder; ensure dedup/export are audited; opt-in network only with explicit `--confirm-network`.
- Dependencies: Stage 1.
- Acceptance: synthetic-only discovery passes; live discovery refused without `--confirm-network`; dedup/audit present.
- Automated tests: existing discovery/finder tests; new synthetic-only gateway test.
- Manual verification: run `discover plan` offline; confirm no network write.
- Security/data risk: outbound network must stay opt-in; no real customer data in CI.
- Complexity: small.

### Stage 4 — Client intake and approved requirements
- Deliverable: `client_requirements` lifecycle (DRAFT → READY_FOR_REVIEW → APPROVED) with hash-verified scope + human approval; requirements validation (A's `requirements.py` logic) integrated into B.
- Dependencies: Stage 2.
- Acceptance: invalid payloads rejected; approval gate requires non-machine actor; scope hash persisted.
- Automated tests: existing `test_requirements_document_lifecycle` / `test_requirements_approval_gate` + new transition tests.
- Manual verification: create a requirements doc, advance statuses, confirm approval recorded.
- Security/data risk: requirements may contain customer data; export must be tenant-scoped.
- Complexity: medium.

### Stage 5 — Proposal and approval workflow
- Deliverable: proposal draft → approve (human actor) → invoice/payment state; send/provider calls gated by `send_performed` / `provider_call_performed` and never auto-send.
- Dependencies: Stage 4.
- Acceptance: cross-tenant proposal creation rejected; approval requires human actor; payment verification does not auto-send.
- Automated tests: `test_proposal_and_invoice_workflow`, `test_proposal_cross_tenant_negative` + negative cross-tenant tests.
- Manual verification: create, approve, invoice, pay; confirm `send_performed=False`.
- Security/data risk: none (no outbound messaging).
- Complexity: small.

### Stage 6 — Delivery workflow and acceptance testing
- Deliverable: project/task/proposal/contract/renewal state machine (port A's `workflow.py` + test parity), local-only; no production deployment.
- Dependencies: Stage 5.
- Acceptance: valid transition tables; invalid transitions rejected (409); delivery tasks generated.
- Automated tests: `test_delivery_workflow.py` (ported) + B's revenue-workflow tests.
- Manual verification: step a synthetic project through its gates on a scratch DB.
- Security/data risk: none.
- Complexity: medium.

### Stage 7 — Backup/restore and operational visibility
- Deliverable: store-level `backup()`/`restore()` → API endpoints + CLI `db-backup`/`db-restore`; restore validates integrity + schema; retention/exports/deletion endpoints documented behind founder decisions.
- Dependencies: Stage 6 (store methods hardened).
- Acceptance: B's existing backup/restore drill passes; restore refuses overwrite; restore re-validates integrity/schema; API endpoints return consistent JSON.
- Automated tests: `test_store_backup_and_restore`, `test_store_restore_refuses_overwrite` (fixed), new API/CLI tests.
- Manual verification: backup → restore into a fresh file → read back invoices/prospects.
- Security/data risk: restore must never overwrite an existing DB; backup retention/encryption still undecided.
- Complexity: medium.

### Stage 8 — Controlled paid-pilot readiness
- Deliverable: a narrow, demonstrable workflow (lead → qualification → proposal draft → approval → invoice state) using **synthetic-only** data; a pricing hypothesis labeled unvalidated; consent/pilot plan documented (`PAID_PILOT_PLAN.md`); zero live sending.
- Dependencies: Stages 1–7.
- Acceptance: end-to-end synthetic loop works; no live network; no real customer data; audit events recorded for approvals; opt-outs sticky.
- Automated tests: full B suite green + pilot scenario script.
- Manual verification: run the narrow workflow on disposable data and present the outcome.
- Security/data risk: pilot must stay synthetic; any real customer data requires explicit founder approval before processing.
- Complexity: medium.

### Stage 9 — Public production readiness
- Deliverable: only if Stage 8 demonstrates the narrow workflow and the founder approves the pilot; then production hardening (serious auth, HTTPS/CORS allowlist, backup encryption/retention, retention job, structured-log review, monitoring).
- Dependencies: Stage 8 confirmed.
- Acceptance: founder-approved pilot outcomes; production config passes validate_prod_settings; backups restore-tested.
- Automated tests: CI full suite + operations smoke.
- Manual verification: 1-customer live demo; no production data touched.
- Security/data risk: production deployment; requires accountable approver, rollback plan, monitoring.
- Complexity: large.

---

## 10. Questions requiring founder decisions

1. **Canonical repo and platform shape** — B is recommended as canonical; should the team re-platform to PostgreSQL (recommended for multi-tenant shared hosting) or keep SQLite single-tenant? (A's `SECURITY_ARCHITECTURE.md` and B's `PAID_PILOT_PLAN.md` both flag SQLite is not sufficient shared hosting.)
2. **Production config** — confirm `main.py` must use `create_app_for_prod` (fail-fast with dev defaults rejected) before any container deployment.
3. **Retention policy** — which retention periods apply to `companies`, `prospects`, `source_evidence`, `audit_events`, `invoices`, `payment_requests`? No deletion job exists yet.
4. **Pricing hypothesis** — approve Hypothesis A/B labels as testable, not validated, before any pilot conversation.
5. **Pilot scope** — single Maharashtra industrial-services ICP; no live network discovery without operator confirmation; opt-in `send_performed` only.
6. **Data handling for pilot** — synthetic/public-domain data only; any real customer data requires explicit founder approval.
7. **Hosting mode** — client-hosted, client-local, media-house-managed, or hybrid for the first paying customer; drives encryption/key management and backup retention.
8. **Audit identity** — accept free-text `actor` for now, or require authenticated principal + tenant_id on all audit events before pilot scale.
9. **Payment/recurring billing** — no real payment processing; confirm manual/invoice-only handoff is acceptable for the narrow pilot.
10. **Test acceptance** — approve a stricter test-gating policy (e.g., "any hanging test blocks CI") so the single hanging test is fixed as a gate, not a known-failure.

---

**Report written to:** `/home/nazarax/media-house/docs/REPOSITORY_RECONCILIATION_AUDIT.md` (new file, not committed).
