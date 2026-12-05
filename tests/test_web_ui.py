"""Tests for the Phase 4 static web UI."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_api import _app  # noqa: E402


STATIC_ASSETS = [
    "/assets/css/app.css",
    "/assets/js/app.js",
    "/assets/js/portal.js",
    "/assets/js/common.js",
    "/assets/js/auth.js",
    "/assets/js/tabs/overview.js",
    "/assets/js/tabs/prospects.js",
    "/assets/js/tabs/outreach.js",
    "/assets/js/tabs/pipeline.js",
    "/assets/js/tabs/jobs.js",
    "/assets/js/tabs/admin.js",
]


def _client():
    client, tmp = _app()
    return client, tmp


def test_app_and_portal_routes_serve_html_with_security_headers():
    client, tmp = _client()
    with tmp:
        for path in ("/app", "/portal"):
            response = client.get(path)
            assert response.status_code == 200, response.text
            assert "text/html" in response.headers["content-type"]
            assert "no-store" in response.headers["cache-control"].lower()
            assert response.headers.get("x-content-type-options") == "nosniff"
            assert response.headers.get("x-frame-options") == "DENY"
            csp = response.headers.get("content-security-policy", "")
            assert "default-src 'self'" in csp
            assert "script-src 'self'" in csp
            assert "object-src 'none'" in csp


def test_static_assets_load_with_expected_types_and_headers():
    client, tmp = _client()
    with tmp:
        for path in STATIC_ASSETS:
            response = client.get(path)
            assert response.status_code == 200, f"{path}: {response.text}"
            assert response.headers.get("x-content-type-options") == "nosniff"
            # Unversioned asset URLs must revalidate so a shipped fix is not
            # masked by a stale browser cache.
            assert "no-cache" in response.headers.get("cache-control", "").lower()
            content_type = response.headers.get("content-type", "")
            if path.endswith(".css"):
                assert "text/css" in content_type
            if path.endswith(".js"):
                assert "javascript" in content_type


def test_existing_root_and_api_routes_are_untouched():
    client, tmp = _client()
    with tmp:
        root = client.get("/")
        assert root.status_code == 200
        body = root.json()
        assert body["service"] == "Media House API"
        assert body["version"] == "0.1.0"
        assert "docs" in body

        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"


def test_html_has_no_inline_script_or_unsafe_token_url_patterns():
    client, tmp = _client()
    with tmp:
        for path in ("/app", "/portal"):
            html = client.get(path).text
            assert "<script>" not in html.lower()
            assert "javascript:" not in html.lower()
            assert "onerror=" not in html.lower()
            assert "onload=" not in html.lower()
            assert "localstorage" not in html.lower()
            assert re.search(r"token=[^&\s\"']+", html, flags=re.I) is None
            assert 'src="/assets/js/' in html


def test_static_asset_path_traversal_is_rejected():
    client, tmp = _client()
    with tmp:
        response = client.get("/assets/../app.html")
        assert response.status_code in {404, 400}


def _js(relative: str) -> str:
    root = Path(__file__).resolve().parent.parent
    return (root / "media_house_api" / "static" / "assets" / "js" / relative).read_text(encoding="utf-8")


def test_prospects_tab_matches_prospect_contract():
    source = _js("tabs/prospects.js")
    assert "lead_status" in source
    assert "body: JSON.stringify({ lead_status: select.value })" in source
    assert "method: \"POST\"" in source
    assert 'method: "PATCH"' not in source
    # GET /api/prospects is a plain array, not a cursor page.
    assert "withCursor" not in source
    assert "applyPage" not in source
    # Creating a prospect requires the numeric company_id.
    assert 'labelInput("company_id", "Company ID", true, "number")' in source
    assert "body.company_id = Number(body.company_id)" in source


def test_jobs_tab_uses_attempts_field():
    source = _js("tabs/jobs.js")
    assert "row.attempts" in source
    assert "attempt_count" not in source
    # Actions are only offered where the API accepts them.
    assert 'state === "failed" || state === "dead_letter"' in source
    assert 'state === "queued" || state === "running"' in source


def test_outreach_tab_shows_recorded_approval():
    source = _js("tabs/outreach.js")
    # Draft rows keep status=PENDING_APPROVAL; approval lives in approved_at.
    assert "row.approved_at" in source
    assert '"Approved"' in source
    # Approved drafts offer dispatch; unapproved ones offer approval.
    assert "const approved = Boolean(row.approved_at)" in source


def test_pipeline_tab_matches_pipeline_contracts():
    source = _js("tabs/pipeline.js")
    # Meetings are addressed by prospect, not company, and require an offset-aware timestamp.
    assert '["id", "prospect_id", "title", "status", "scheduled_at"]' in source
    assert 'input("prospect_id", "Prospect ID", true, "number")' in source
    assert "datetime-local" not in source
    assert "+05:30" in source
    # Requirements are stored as a full document, not a title/description pair.
    assert "document_version" in source
    assert "business_problem" in source
    assert "data_handling" in source
    assert "hosting_mode" in source
    # Proposals/invoices/renewals use the real foreign keys and columns.
    assert "total_amount" not in source
    assert "invoice_number" not in source
    assert "renewal_date" not in source
    assert "renewal_due" in source
    assert "expected_value" in source
    # POST /invoices/{id}/pay requires a JSON object body.
    assert '"Invoice marked paid.", {})' in source
    # A settled invoice no longer offers pay/verify.
    assert 'row.status === "PENDING"' in source


def test_admin_tab_matches_auth_contracts():
    source = _js("tabs/admin.js")
    assert 'table(["occurred_at", "action", "actor"]' in source
    assert "actor_email" not in source
    assert "outcome" not in source
    assert "row.active" in source
    assert "is_active" not in source
    assert '["admin", "operator", "viewer"]' in source
    # "client" is a session's network client (ip/user_agent); there is no
    # client field on the auth rows for a cell to read.
    assert "row.client" not in source
    assert "row.ip" in source and "row.user_agent" in source
    assert '["operator", "viewer"]' in source


def test_portal_tab_uses_explicit_client_scope_and_portal_columns():
    source = _js("portal.js")
    # /api/auth/me has no client_id, so the portal must resolve the scope itself.
    assert "user.client_id" not in source
    assert 'CLIENT_PARAM = "client_id"' in source
    assert "URLSearchParams" in source
    assert '["id", "company_name", "lead_status", "region"]' in source
    assert '"geography"' not in source
    assert '["id", "document_version", "status"]' in source
    assert '"invoice_number"' not in source
    assert '"total_amount"' not in source
    assert '["id", "subject", "status", "created_at"]' in source


def test_pager_refreshes_in_place_and_no_form_submits_fields_in_the_url():
    common = _js("common.js")
    # One stable pager node that recomputes its controls, instead of a new node
    # per load that leaves the attached pager frozen on page 1.
    assert "wrap.refresh = render" in common
    assert "function render()" in common
    assert "wrap.append(previous, label, next)" in common
    for relative in ("tabs/admin.js", "tabs/jobs.js"):
        source = _js(relative)
        assert "page.refresh();" in source, relative
        assert "replaceWith(pager(" not in source, relative

    # A failure to load the page script must not turn a form submit into a GET
    # that puts passwords or invitation tokens in the query string.
    root = Path(__file__).resolve().parent.parent / "media_house_api" / "static"
    for name in ("app.html", "portal.html"):
        html = (root / name).read_text(encoding="utf-8")
        forms = re.findall(r"<form\b[^>]*>", html, flags=re.I)
        assert forms, name
        for tag in forms:
            assert 'method="post"' in tag, f"{name}: {tag}"


def test_loading_does_not_clear_the_shared_status_line():
    common = _js("common.js")
    # A reload follows most status() calls ("CSV import completed."). If
    # loading() cleared #global-status, the message would vanish before the
    # user could read it, which is what the browser file-picker check caught.
    start = common.index("export function loading(")
    body = common[start:common.index("}", common.index("return el(\"div\"", start))]
    assert "clear(" not in body
    assert 'clear(document.getElementById("global-status"))' not in common
    # status() still owns the line, and writes to whichever banner is on screen
    # (the workspace banner and the sign-in banner live in different branches).
    assert 'function statusTarget()' in common
    assert 'document.getElementById("global-status")' in common
    assert 'document.getElementById("auth-status")' in common


def test_tab_switch_clears_the_shared_status_line():
    # loading() no longer clears #global-status, so navigation has to, or the
    # previous tab's message would stay on screen under the new tab.
    auth = _js("auth.js")
    start = auth.index("export function setupTabs(")
    body = auth[start:]
    click = body.index('button.addEventListener("click"')
    handler = body[click:body.index("});", click)]
    assert 'status("");' in handler


def test_admin_tab_hides_self_role_and_activation_actions():
    # The API refuses self role/activation changes, so the signed-in account's
    # row must not offer them; other rows keep the full set.
    app = _js("app.js")
    assert "renderAdmin(panel, user)" in app
    admin = _js("tabs/admin.js")
    assert "export function renderAdmin(panel_, currentUser)" in admin
    assert "userCell(name, row, load, currentId, resetTarget)" in admin
    start = admin.index("function userCell(")
    body = admin[start:admin.index("\nfunction ", start + 10)]
    # The self row returns only the unlock action; the full set follows it.
    own_row = body.index("if (self) return")
    own_branch = body[own_row:body.index("  // Roles are admin", own_row)]
    assert "unlock" in own_branch
    assert "/role`" not in own_branch
    assert "deactivate" not in own_branch
    full = body[body.index("  // Roles are admin", own_row):]
    assert "deactivate" in full and "/role`" in full


def test_csv_import_reports_counts_and_rerenders_the_list():
    # POST /api/leads/import returns counts. Discarding them left the operator
    # unable to tell what an import actually changed, so the panel now renders
    # the summary and reloads the table.
    source = _js("tabs/prospects.js")
    assert 'id: "import-result"' in source
    assert "importSummary(" in source and "importMessage(" in source
    for field in (
        "rows_read",
        "companies_created",
        "companies_updated",
        "prospects_created",
        "prospects_updated",
        "source_evidence_added",
    ):
        assert field in source, field
    start = source.index("function importForm(")
    handler = source[start:source.index("function importSummary(", start)]
    assert "clear(result).appendChild(importSummary(" in handler
    assert "notify(importMessage(" in handler
    assert "reload();" in handler
    # The counts are shown as KPI cards, not only in a toast that fades.
    assert "kpi(" in source[source.index("function importSummary("):]


def test_admin_can_list_and_revoke_sessions_from_the_ui():
    source = _js("tabs/admin.js")
    assert "Live sessions" in source
    # The table names the owner and the client rather than a bare user id.
    assert '["id", "user", "created_at", "expires_at", "client", "actions"]' in source
    assert "user_email" in source
    assert "/api/auth/sessions/${row.id}/revoke" in source
    start = source.index("function sessionsSection(")
    body = source[start:source.index("\n// ---------- Audit", start)]
    assert "confirmAction(" in body
    assert "notify(" in body


def test_admin_can_mint_a_password_reset_link_from_the_ui():
    source = _js("tabs/admin.js")
    assert "/password-reset`" in source
    assert "/password-resets/${request.reset_id}/link`" in source
    # The link points at the reset screen the app already serves.
    assert "/app?reset=" in source
    assert 'id: "reset-link"' in source
    assert "navigator.clipboard.writeText" in source
    start = source.index("async function resetPasswordLink(")
    body = source[start:source.index("\nfunction resetLinkCard", start)]
    assert "confirmAction(" in body
    assert 'confirmLabel: "Create reset link"' in body


def test_reset_links_open_the_reset_screen_with_the_token_filled():
    # A minted link is a URL, so the app has to consume ?reset= itself.
    auth = _js("auth.js")
    start = auth.index("const resetToken =")
    body = auth[start:auth.index("if (token())", start)]
    assert 'get("reset")' in body
    assert "#reset-form input[name=token]" in body
    assert "showOnly(resetScreen)" in body


def test_browser_audit_script_is_committed_and_self_contained():
    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "browser_audit.py"
    assert script.exists()
    source = script.read_text(encoding="utf-8")
    # It boots its own server against throwaway databases and fails the run.
    assert "MEDIA_HOUSE_DB" in source and "MEDIA_HOUSE_AUTH_DB" in source
    assert "tempfile.mkdtemp" in source
    assert "sys.exit(main())" in source
    assert "return 1" in source
    # Every surface the audit claims to cover is actually driven.
    for marker in ("set_input_files", "Import CSV", "reset-link", "Revoke"):
        assert marker in source, marker


def test_audit_resolves_chromium_from_playwright_browsers_path(tmp_path, monkeypatch):
    """CI installs the browser into PLAYWRIGHT_BROWSERS_PATH, not ~/.cache."""
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "browser_audit_under_test", root / "scripts" / "browser_audit.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    chrome = tmp_path / "chromium-9999" / "chrome-linux64" / "chrome"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("", encoding="utf-8")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.delenv("MEDIA_HOUSE_CHROME", raising=False)

    assert module.resolve_chrome(None) == str(chrome)


def test_reset_link_action_reloads_through_its_caller():
    # A caught ReferenceError here only shows up as a "reload is not defined"
    # failure banner, which the browser audit now also checks for.
    source = _js("tabs/admin.js")
    assert "resetPasswordLink(row, resetTarget, reload)" in source
    assert "async function resetPasswordLink(row, holder, reload)" in source
    start = source.index("async function resetPasswordLink(")
    body = source[start:source.index("\nfunction resetLinkCard", start)]
    assert "reload();" in body
