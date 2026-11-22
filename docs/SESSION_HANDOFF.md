# Session Handoff — Media House

**Purpose:** Resume checkpoint after **Phase 10 (customer meeting records)**.
This replaces the Phase 8 handoff that previously occupied this file; that text
remains in git history at commit `7f676be`.

---

## 1. Exact repository, branch and commit

- **Canonical repository:** `/home/nazarax/media-house`
- **Branch:** `fix/p8-workflow-increment` (no upstream configured)
- **HEAD (verified):** `25a2b786fd035c909116b30f381ab1ac2eadca86`
  — "P9: qualified prospect workflow - proposal scope/version content hash,
  full lifecycle transitions, and tests"
- **Phase 10 is uncommitted:** 3 modified files, 1 untracked file (see §2).
- **Separate diverged clone:** `/home/nazarax/Media House` (branch
  `fix/release-readiness-20261023`, HEAD `cf1b945`) was **not modified**.
- No stash entries, no commits, no push, no branch switch, no reset/clean.

---

## 2. Uncommitted Phase 10 changes

| File | State | Contents |
|---|---|---|
| `media_house/store.py` | modified | `meetings` table (tenant-linked, `send_performed` pinned to 0 by CHECK) plus `create_meeting`, `get_meeting`, `list_meetings`, `get_meeting_raw`, `update_meeting`, `cancel_meeting`, `complete_meeting`, `no_show_meeting`, `_meeting_row` |
| `media_house_api/main.py` | modified | imports and registers `meetings` router under `settings.api_prefix` |
| `media_house_api/routers/meetings.py` | **untracked (new)** | meeting endpoints: create, list, detail, patch, cancel, complete, no-show; tenant guard; PATCH validation |
| `tests/test_api.py` | modified | 7 meeting tests (store lifecycle, cross-tenant isolation, create validation, naive datetime rejection, admin scope, invalid date, PATCH validation + prospect scope) |

The meeting lifecycle is `SCHEDULED → COMPLETED | CANCELLED | NO_SHOW`. Terminal
states are not reopened. There are no calendar, email, or messaging calls, and
`meetings.send_performed` can never be set to 1, so no outbound send is
representable.

---

## 3. Defects found and repaired during this phase

1. **`get_client_requirement` had been destroyed.** The Phase 10 store edits
   replaced its `def` line with `_meeting_row` and left the original body as
   unreachable code, so `create_client_requirement`,
   `update_client_requirement` and `routers/client_requirements.py` all raised
   `AttributeError`. Restored the method verbatim above the meetings block and
   removed the orphaned body.
2. **`created_by` was overwritten with the previous status label.** `cancel_meeting`,
   `complete_meeting` and `no_show_meeting` passed `created_by=current_status`;
   they now pass only `status`, so the actor column is preserved.
3. **Invalid-transition test asserted the wrong tenant's result.** It called
   `POST /meetings/{id}/complete` with another company's token and expected 400;
   404 is the correct fail-closed answer, so the case never ran. The test now
   cancels as the owning operator (asserting `200`, `CANCELLED`,
   `created_by == "Alice"`) and then expects 400 for the illegal transition.
4. **`PATCH /meetings/{id}` wrote unvalidated input.** It pushed `status` and
   `scheduled_at` straight into SQLite, so a bad status surfaced as a 500 from
   the CHECK constraint and datetimes were stored in whatever format arrived.
   PATCH now validates the whole body before any write and then applies one
   update: unknown/non-updatable fields (e.g. `send_performed`), empty body,
   blank `title`, non-string `agenda`/`notes`, malformed `scheduled_at`
   (normalized to `...Z`), unknown `status`, reopening to `SCHEDULED`, and any
   status move on a non-`SCHEDULED` meeting are all 400s.
5. **`GET /meetings?prospect_id=N` always failed.** The route passed both
   `company_id` and `prospect_id`, and `list_meetings` rejects that combination,
   while never checking that the prospect belonged to the caller's company. The
   route now verifies ownership (404 for another company or an unknown id) and
   then lists by `prospect_id` alone; without the filter it lists by company.
6. **`POST /meetings` returned 500s for bad input.** It indexed
   `payload["prospect_id"]` directly (`KeyError`), accepted any type for
   `prospect_id`/`timezone`, and let a nonexistent prospect escape as an
   unhandled `NotFoundError`. Create now validates `prospect_id` (positive
   int, bools and numeric strings rejected), `title` (non-empty), `timezone`
   (non-empty, defaults to `UTC`) and `scheduled_at` (present, ISO-8601,
   normalized) as 400s, and resolves the prospect as 404 before writing.
   Dead leftovers were also removed: unused imports, `_MACHINE_ACTOR_VALUES`,
   `_now_iso`, the uncalled `get_meeting_raw`, and the unused
   `current_status` parameter on the three store transitions.
7. **Unknown meeting ids returned 500.** `GET`, `PATCH` and the transition
   routes called `store.get_meeting` directly, and `NotFoundError` has no
   handler in `main.py`. One `_meeting_for_company` helper now maps a missing
   meeting to 404 and is used by every scoped route. The same pass collapsed
   the three duplicated store transitions into `_transition_meeting`, unified
   the create/PATCH field validators into `_clean_*` helpers, merged the two
   prospect lookups, and removed redundant `response_model` and
   `status_code=200` declarations.
8. **Host-zone-dependent scheduling, and create without a scope.** A
   `scheduled_at` value without a `Z`/offset was converted with the host's
   timezone, so the stored UTC instant depended on the server. Naive values
   now get a 400 instead. `POST /meetings` also requires a company scope
   (403 for a `company_id = None` caller), removing the asymmetry where the
   bootstrap admin could create a meeting it could never read.

---

## 4. Verification results (actual command output)

Environment: repo-local `.venv` (Python 3.12, required by `pyproject.toml`).

- `.venv/bin/python -m py_compile media_house/store.py media_house_api/main.py media_house_api/routers/meetings.py tests/test_api.py` → **OK**
- `.venv/bin/python -m pytest tests/test_api.py -q` → **34 passed**, 1 warning, exit 0
- `.venv/bin/python -m pytest tests/ -q` → **99 passed, 51 skipped, 59 subtests passed**, 1 warning, exit 0

For context, before the repair the same commands gave **4 failed / 26 passed**
(`test_api.py`) and **4 failed / 91 passed** (full suite).

Not verified: no uvicorn server was started and no browser or live HTTP request
was made. Behaviour is covered only by the in-process `TestClient` suite.

---

## 5. Facts the next phase may rely on

- Starting checkpoint for this branch: `df387ab` (`main`).
- HEAD is `25a2b78` (Phase 9). Phase 10 sits on top of it, uncommitted.
- Meeting routes all require a company scope: a caller with `company_id = None`
  (the bootstrap admin) gets 403 on create as well as on read, update and
  transition.
- Meeting reads/writes are company-scoped: the caller's `company_id` must own the
  meeting's prospect; cross-tenant reads, updates and transitions return 404.
- `scheduled_at` must carry a `Z` or an explicit UTC offset; naive values are
  rejected with 400 instead of being interpreted in the host timezone.
- `send_performed` is forced to 0 by a CHECK constraint; the API exposes it as a
  boolean and never accepts it as input.
- Meeting timestamps are stored normalized as `YYYY-MM-DDTHH:MM:SSZ`.

---

## 6. Known gaps / unresolved work

- `timezone` is validated as a non-empty string on create and PATCH, not as a
  known IANA zone (no `tzdata` dependency exists in this project).
- No optimistic concurrency: two PATCHes can overwrite each other; `updated_at`
  is refreshed but not used as a precondition.
- `README.md` has no phase log, so this file is the only phase record.
- `docs/DATA_RETENTION.md` and `docs/PAID_PILOT_PLAN.md` do not mention meetings.

### Open review findings (fresh-eyes pass, still uncommitted)

- **Detached meetings.** `meetings.prospect_id` is `REFERENCES prospects(id)
  ON DELETE SET NULL` and foreign keys are enforced, but no code path deletes
  prospects today (`DELETE FROM prospects` appears nowhere). If a row were
  removed by hand, the meeting would become unreachable: detail and
  transitions 404 and it drops out of company listings, because the filter
  uses `prospect_id IN (SELECT id FROM prospects WHERE company_id = ?)`.
  Decide between cascading the delete and surfacing orphans deliberately.
- **Two ways to end a meeting.** `PATCH {"status": ...}` duplicates the
  dedicated `/cancel`, `/complete` and `/no-show` endpoints. Dropping status
  from PATCH would remove `_TRANSITION_TARGETS`, one validation branch and
  two test assertions; it was kept because PATCH input validation was an
  explicit requirement.
- **No index on `meetings(prospect_id)`**, which both listing and the tenant
  check filter on. Irrelevant at current data volumes.
- `_transition_meeting` raises `NotFoundError` when called directly on a
  meeting whose prospect is NULL; the router pre-checks, so the API path is
  unaffected.

---

## 7. Next safe steps

1. Review the uncommitted diff, then commit Phase 10 on
   `fix/p8-workflow-increment` **when explicitly authorized**. Do not push,
   merge, or deploy from this branch without a separate instruction.
2. If hardening continues, close the `POST /meetings` `KeyError` path and add
   real IANA timezone validation (which needs a `tzdata` dependency decision).
3. Keep the fail-closed tenant pattern: resolve the company from the
   authenticated caller, never from the request body, and return 404 rather than
   403 for resources in another company.

---

## 8. Explicit non-actions in this phase

No reset, clean, stash, branch switch, commit, push, merge, deploy, migration, or
customer contact was performed. No secrets or credentials were added. The
untracked router file and every pre-existing modification were preserved.
