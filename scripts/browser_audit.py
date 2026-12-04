#!/usr/bin/env python3
"""End-to-end browser audit for the static operator and client-portal UI.

Boots the API against throwaway SQLite databases, drives a real Chromium
session through both surfaces, and exits non-zero if any assertion fails.

Usage (from the repository root):

    .venv/bin/python scripts/browser_audit.py

If Playwright is not installed in the active interpreter, run it through uv:

    uv run --with playwright python scripts/browser_audit.py

Chromium is looked up in the Playwright browser cache, so a browser installed
by any Playwright version can be reused. Override the binary with --chrome or
MEDIA_HOUSE_CHROME. To point the audit at an already running server instead of
booting one, pass --base-url.

Options:
    --base-url URL   Use a running server (no booting, no throwaway databases).
    --chrome PATH    Chromium binary to launch.
    --headful        Show the browser window.
    --keep           Keep the throwaway database directory and print its path.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROOT_EMAIL = "admin@local"
ROOT_PASSWORD = "Phase4Test!2026"

# Two leads that satisfy every required CSV column. The company names carry a
# run suffix so repeated runs against the same database stay unique.
CSV_HEADER = (
    "company_name,region,industry,source_url,source_checked_at,verified_status,"
    "contact_name,contact_role,contact_channel,contact_email,"
    "channel_permission_status,fit_reason,opt_out,notes\n"
)


class Audit:
    """Collects assertion results so the run can report every failure."""

    def __init__(self) -> None:
        self.passed = 0
        self.failures: list[str] = []

    def check(self, label: str, ok: bool, detail: str = "") -> bool:
        if ok:
            self.passed += 1
            print(f"PASS  {label}")
        else:
            self.failures.append(f"{label}: {detail}")
            print(f"FAIL  {label}" + (f"  [{detail}]" if detail else ""))
        return bool(ok)

    def summary(self) -> int:
        total = self.passed + len(self.failures)
        print(f"\n{self.passed}/{total} checks passed")
        if self.failures:
            print(f"{len(self.failures)} FAILED:")
            for item in self.failures:
                print(f"  - {item}")
            return 1
        print("ALL CHECKS PASSED")
        return 0


# --------------------------------------------------------------------------- #
# HTTP helpers (seeding and link verification go through the same API the UI
# uses, so the browser is exercised against real records).
# --------------------------------------------------------------------------- #


class Client:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def call(self, method: str, path: str, token: str | None = None, body=None, raw: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read()
            if raw:
                return payload.decode()
            return json.loads(payload) if payload else None

    def login(self, email: str, password: str) -> dict:
        return self.call("POST", "/api/auth/login", body={"email": email, "password": password})

    def wait_ready(self, timeout: float = 45.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.call("GET", "/api/health")
                return True
            except Exception:
                time.sleep(0.4)
        return False


# --------------------------------------------------------------------------- #
# Browser plumbing
# --------------------------------------------------------------------------- #


def resolve_chrome(explicit: str | None) -> str | None:
    """Return a Chromium binary from the Playwright cache, if one exists."""
    if explicit:
        return explicit
    if os.environ.get("MEDIA_HOUSE_CHROME"):
        return os.environ["MEDIA_HOUSE_CHROME"]
    # Follow PLAYWRIGHT_BROWSERS_PATH when it is set (CI caches the browsers
    # there); otherwise use Playwright's own Linux default. Newer builds ship
    # as chrome-linux64/chrome, older ones as chrome-linux/chrome.
    roots = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        roots.append(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
    roots.append(os.path.expanduser("~/.cache/ms-playwright"))
    for root in roots:
        pattern = os.path.join(root, "chromium-*", "chrome-linux*", "chrome")
        candidates = sorted(glob.glob(pattern), reverse=True)
        if candidates:
            return candidates[0]
    return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def start_server(data_dir: Path, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env.update(
        MEDIA_HOUSE_DB=str(data_dir / "db.sqlite3"),
        MEDIA_HOUSE_AUTH_DB=str(data_dir / "auth.sqlite3"),
        MEDIA_HOUSE_JOBS_DB=str(data_dir / "jobs.sqlite3"),
        MEDIA_HOUSE_ADMIN_PASSWORD=ROOT_PASSWORD,
    )
    log = (data_dir / "server.log").open("w")
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "media_house_api.main:create_app",
         "--factory", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
    )
    process.audit_log = log  # type: ignore[attr-defined]
    return process


def stop_server(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
    log = getattr(process, "audit_log", None)
    if log is not None:
        log.close()


# --------------------------------------------------------------------------- #
# The audit itself
# --------------------------------------------------------------------------- #


def run_audit(page, client: Client, audit: Audit, csv_path: Path, suffix: str,
              company: dict, scoped_email: str, reset_password: str,
              page_errors: list[str]) -> None:
    base = client.base_url

    def clear_toasts() -> None:
        page.evaluate("document.querySelectorAll('.toast').forEach((node) => node.remove())")

    def newest_toast() -> str:
        page.wait_for_selector(".toast", timeout=8000)
        return page.locator(".toast").last.inner_text()

    # ---- Sign-in ---------------------------------------------------------- #
    page.goto(base + "/app", wait_until="networkidle")
    audit.check("sign-in screen is shown", page.locator("#login-screen").is_visible())
    audit.check("workspace is hidden before sign-in", not page.locator("#app-shell").is_visible())

    page.fill("#login-form input[name=email]", ROOT_EMAIL)
    page.fill("#login-form input[name=password]", "definitely-not-the-password")
    page.click("#login-form button[type=submit]")
    page.wait_for_timeout(900)
    audit.check(
        "a rejected sign-in explains itself on the auth screen",
        page.locator("#auth-status").is_visible()
        and page.locator("#auth-status").get_attribute("data-kind") == "error",
        page.locator("#auth-status").inner_text()[:120],
    )

    page.fill("#login-form input[name=password]", ROOT_PASSWORD)
    page.click("#login-form button[type=submit]")
    page.wait_for_selector("#app-shell", state="visible", timeout=10000)
    page.wait_for_timeout(1200)
    # The chip shows the display name; the welcome line carries the address.
    audit.check("the signed-in account is named in the header",
                ROOT_EMAIL in page.locator("#welcome-line").inner_text()
                and page.locator("#session-name").inner_text().strip() not in ("", "Signed out"),
                page.locator("#welcome-line").inner_text())
    audit.check("sidebar renders six tabs", page.locator("#tabs .tab").count() == 6,
                page.locator("#tabs .tab").count())

    # ---- Overview --------------------------------------------------------- #
    page.wait_for_timeout(800)
    audit.check("overview renders KPI cards", page.locator(".kpi").count() >= 4,
                page.locator(".kpi").count())
    audit.check("health chip reports operational",
                "operational" in page.locator("#health-status").inner_text().lower(),
                page.locator("#health-status").inner_text())
    audit.check("no loading placeholder is left behind", page.locator(".loading").count() == 0)

    # ---- CSV import, through the real file input -------------------------- #
    prospects = page.locator("#panel-1")
    page.click("#tabs .tab:has-text('Prospects')")
    page.wait_for_selector("#panel-1 table", timeout=10000)

    page.set_input_files("#panel-1 input[type=file]", str(csv_path))
    audit.check("the file input carries the chosen CSV",
                page.locator("#panel-1 input[type=file]").evaluate("(el) => el.files.length") == 1)
    clear_toasts()
    page.click("#panel-1 button:has-text('Import CSV')")
    toast = newest_toast()
    audit.check("import toast reports the row count", "2 rows" in toast, toast)
    audit.check("import toast reports created prospects", "2 prospects created" in toast, toast)

    page.wait_for_selector("#import-result:not([hidden])", timeout=8000)
    # KPI labels are uppercased by CSS, so compare case-insensitively.
    counts = page.locator("#import-result").inner_text().lower()
    audit.check("import result lists the reported counts",
                all(text in counts for text in ("rows read", "companies created", "prospects created")),
                counts[:160].replace("\n", " | "))
    rows_read = page.locator("#import-result .kpi").first.inner_text().split()
    audit.check("rows read reports 2", rows_read[-1] == "2", rows_read)
    audit.check("prospects created reports 2",
                page.locator("#import-result .kpi").nth(3).inner_text().split()[-1] == "2",
                page.locator("#import-result .kpi").nth(3).inner_text())
    audit.check("imported rows appear in the table",
                f"Cedarline Foods {suffix}" in prospects.locator("tbody").inner_text(),
                prospects.locator("tbody").inner_text()[:120].replace("\n", " | "))
    page.screenshot(path=str(csv_path.parent / "import-result.png"), full_page=True)

    # ---- Prospect search and status --------------------------------------- #
    page.fill("#panel-1 .filters input[name=search]", "no-such-company")
    page.click("#panel-1 .filters button[type=submit]")
    page.wait_for_timeout(500)
    audit.check("search with no match shows the empty state", prospects.locator(".empty").count() == 1)
    page.fill("#panel-1 .filters input[name=search]", "cedarline")
    page.click("#panel-1 .filters button[type=submit]")
    page.wait_for_timeout(700)
    audit.check("search narrows to the imported row",
                f"Cedarline Foods {suffix}" in prospects.locator("tbody").inner_text())

    clear_toasts()
    prospects.locator("tbody tr").first.locator("select").select_option("contacted")
    prospects.locator("tbody tr").first.locator("button:has-text('Update')").click()
    toast = newest_toast()
    audit.check("status update reports success", "status updated" in toast.lower(), toast)
    page.wait_for_timeout(800)
    audit.check("the banner survives the reload that follows a mutation",
                page.locator("#global-status").is_visible()
                and "status updated" in page.locator("#global-status").inner_text().lower())

    # ---- Outreach --------------------------------------------------------- #
    page.click("#tabs .tab:has-text('Outreach')")
    page.wait_for_selector("#panel-2 table", timeout=10000)
    clear_toasts()
    page.locator("#panel-2 tr button:has-text('Approve')").first.click()
    toast = newest_toast()
    audit.check("draft approval reports success", "approved" in toast.lower(), toast)
    page.wait_for_timeout(900)
    audit.check("approved draft offers dispatch",
                page.locator("#panel-2 button:has-text('Dispatch')").count() == 1)

    # ---- Pipeline --------------------------------------------------------- #
    page.click("#tabs .tab:has-text('Pipeline')")
    page.wait_for_selector("#panel-3 table", timeout=10000)
    audit.check("pipeline lists the seeded meeting", f"Kickoff {suffix}" in page.locator("#panel-3").inner_text())

    meeting_row = page.locator(f"#panel-3 tr:has-text('Kickoff {suffix}')")
    meeting_row.locator("button:has-text('Cancel')").click()
    page.wait_for_selector(".dialog", timeout=5000)
    audit.check("cancelling a meeting asks first", page.locator(".dialog").is_visible())
    page.click(".dialog button:has-text('Cancel')")
    page.wait_for_timeout(400)
    audit.check("dismissing the dialog changes nothing",
                "scheduled" in page.locator("#panel-3").inner_text().lower())

    clear_toasts()
    meeting_row.locator("button:has-text('Cancel')").click()
    page.wait_for_selector(".dialog", timeout=5000)
    page.click(".dialog button:has-text('Confirm')")
    toast = newest_toast()
    audit.check("confirmed cancellation reports success", "cancelled" in toast.lower(), toast)
    page.wait_for_timeout(800)
    audit.check("the meeting is cancelled in the table",
                "cancelled" in page.locator("#panel-3").inner_text().lower())

    clear_toasts()
    page.locator("#panel-3 tr:has-text('INR') button:has-text('Pay')").first.click()
    toast = newest_toast()
    audit.check("invoice payment reports success", "paid" in toast.lower(), toast)
    page.wait_for_timeout(900)
    clear_toasts()
    page.locator("#panel-3 tr:has-text('PENDING') button:has-text('Verify')").first.click()
    toast = newest_toast()
    audit.check("invoice verification reports success", "verified" in toast.lower(), toast)
    page.wait_for_timeout(900)
    audit.check("invoice settles as paid", "paid" in page.locator("#panel-3").inner_text().lower())

    # ---- Jobs ------------------------------------------------------------- #
    page.click("#tabs .tab:has-text('Autonomous Jobs')")
    try:
        page.wait_for_selector("#panel-4 table", timeout=10000)
    except Exception:
        # Leave something actionable in the log before the traceback.
        print("panel-4 hidden:", page.locator("#panel-4").get_attribute("hidden"))
        print("panel-4 text:", page.locator("#panel-4").inner_text()[:300].replace("\n", " | "))
        print("page errors:", page_errors[:3])
        raise
    audit.check("jobs tab lists the seeded job", "discover_leads" in page.locator("#panel-4").inner_text())
    audit.check("jobs tab renders its pager", page.locator("#panel-4 .pagination").is_visible())

    # ---- Admin: companies -------------------------------------------------- #
    page.click("#tabs .tab:has-text('Admin')")
    page.wait_for_selector("#panel-5 table", timeout=10000)
    page.wait_for_timeout(700)
    own_row = page.locator(f"#panel-5 tr:has-text('{ROOT_EMAIL}')")
    audit.check("the signed-in row offers only Unlock",
                [text.strip() for text in own_row.first.locator("td.actions button").all_inner_texts()] == ["Unlock"],
                own_row.first.locator("td.actions button").all_inner_texts())
    audit.check("the signed-in row cannot change its own role",
                own_row.first.locator("select").count() == 0)

    page.locator(f"#panel-5 tr:has-text('Northwind Media {suffix}') button:has-text('Edit')").first.click()
    page.wait_for_selector(".row-editor", timeout=5000)
    page.fill(".row-editor input >> nth=0", f"Northwind Group {suffix}")
    clear_toasts()
    page.click(".row-editor button:has-text('Save')")
    toast = newest_toast()
    audit.check("company edit reports success", "updated" in toast.lower(), toast)
    page.wait_for_timeout(900)
    audit.check("the renamed company is shown", f"Northwind Group {suffix}" in page.locator("#panel-5").inner_text())

    # ---- Admin: revoke a live session ------------------------------------- #
    # A second session is opened over HTTP so revoking it cannot sign the
    # browser out mid-audit.
    client.login(scoped_email, ROOT_PASSWORD)
    sessions_panel = page.locator("#panel-5 section.panel:has-text('Live sessions')")
    sessions_panel.locator("button:has-text('Refresh')").click()
    page.wait_for_timeout(1200)
    session_rows = sessions_panel.locator("tbody tr")
    before = session_rows.count()
    target = session_rows.filter(has_text=scoped_email).first
    audit.check("the sessions table names the session owner",
                scoped_email in sessions_panel.inner_text(), sessions_panel.inner_text()[:120].replace("\n", " | "))

    clear_toasts()
    target.locator("button:has-text('Revoke')").click()
    page.wait_for_selector(".dialog", timeout=5000)
    audit.check("revoking a session asks first", page.locator(".dialog").is_visible())
    page.click(".dialog button:has-text('Revoke')")
    toast = newest_toast()
    audit.check("session revocation reports success", "revoked" in toast.lower(), toast)
    page.wait_for_timeout(1200)
    after = sessions_panel.locator("tbody tr").count()
    audit.check("the revoked session leaves the table", after == before - 1, f"{before} -> {after}")
    audit.check("revoking reports no failure",
                page.locator("#global-status").get_attribute("data-kind") != "error",
                page.locator("#global-status").inner_text()[:140])

    # ---- Admin: mint a password-reset link -------------------------------- #
    users_panel = page.locator("#panel-5 section.panel:has-text('Users')")
    users_panel.locator(f"tr:has-text('{scoped_email}') button:has-text('Reset password')").first.click()
    page.wait_for_selector(".dialog", timeout=5000)
    audit.check("minting a reset link asks first", page.locator(".dialog").is_visible())
    page.click(".dialog button:has-text('Create reset link')")
    page.wait_for_selector("#reset-link", state="visible", timeout=10000)
    link_value = page.locator("#reset-link .link-field").input_value()
    audit.check("the admin UI shows a reset link", "/app?reset=" in link_value, link_value[:80])
    audit.check("the reset link names the target account",
                scoped_email in page.locator("#reset-link").inner_text())
    # A caught JS error (for example a bad callback name) surfaces only as a
    # failure banner, so check for it explicitly rather than trusting silence.
    audit.check("minting the link reports no failure",
                page.locator("#global-status").get_attribute("data-kind") != "error",
                page.locator("#global-status").inner_text()[:140])
    page.screenshot(path=str(csv_path.parent / "admin-reset-link.png"), full_page=True)

    # The minted link must actually work: open it in a clean context, set a new
    # password, and sign in with it.
    browser = page.context.browser
    fresh = browser.new_context(viewport={"width": 1280, "height": 900})
    reset_page = fresh.new_page()
    reset_page.goto(link_value, wait_until="networkidle")
    audit.check("the reset link opens the reset screen", reset_page.locator("#reset-screen").is_visible())
    audit.check("the reset link fills in its token",
                reset_page.locator("#reset-form input[name=token]").input_value() != "")
    reset_page.fill("#reset-form input[name=password]", reset_password)
    reset_page.click("#reset-form button[type=submit]")
    reset_page.wait_for_timeout(1200)
    audit.check("redeeming the link returns to sign-in",
                reset_page.locator("#login-screen").is_visible()
                and "password reset" in reset_page.locator("#auth-status").inner_text().lower(),
                reset_page.locator("#auth-status").inner_text()[:120])
    fresh.close()
    audit.check("the reset account can sign in with the new password",
                bool(client.login(scoped_email, reset_password)["token"]))

    # ---- Banner and session expiry ---------------------------------------- #
    page.click("#tabs .tab:has-text('Overview')")
    page.wait_for_timeout(500)
    audit.check("switching tabs clears the banner", not page.locator("#global-status").is_visible())

    page.click("#tabs .tab:has-text('Autonomous Jobs')")
    page.wait_for_timeout(400)
    page.evaluate("sessionStorage.setItem('media_house.bearer_token', 'bogus-token')")
    page.click("#panel-4 button:has-text('Refresh')")
    page.wait_for_timeout(1800)
    audit.check("a 401 returns to the sign-in screen", page.locator("#login-screen").is_visible())
    audit.check("a 401 explains why", "sign in again" in page.locator("#auth-status").inner_text().lower(),
                page.locator("#auth-status").inner_text()[:120])

    # ---- Mobile layout ---------------------------------------------------- #
    page.set_viewport_size({"width": 390, "height": 844})
    page.fill("#login-form input[name=email]", ROOT_EMAIL)
    page.fill("#login-form input[name=password]", ROOT_PASSWORD)
    page.click("#login-form button[type=submit]")
    page.wait_for_selector("#app-shell", state="visible", timeout=10000)
    page.wait_for_timeout(1200)
    audit.check("the header resets to the first tab after signing back in",
                page.locator("#page-title").inner_text().strip() == "Overview",
                page.locator("#page-title").inner_text())
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    audit.check("no horizontal overflow at 390px", overflow <= 1, f"{overflow}px")
    page.screenshot(path=str(csv_path.parent / "mobile.png"), full_page=False)
    page.set_viewport_size({"width": 1440, "height": 960})

    # ---- Client portal ---------------------------------------------------- #
    page.goto(f"{base}/portal?client_id={company['id']}", wait_until="networkidle")
    page.wait_for_timeout(1200)
    audit.check("portal reuses the signed-in session", page.locator("#app-shell").is_visible())
    audit.check("portal renders six tabs", page.locator("#tabs .tab").count() == 6,
                page.locator("#tabs .tab").count())
    audit.check("portal lists the client's prospects",
                f"Northwind Group {suffix}" in page.locator("#panel-0").inner_text()
                or f"Northwind Media {suffix}" in page.locator("#panel-0").inner_text())

    page.click("#tabs .tab:has-text('Support')")
    page.wait_for_timeout(600)
    page.fill("#panel-5 input[name=subject]", f"Portal question {suffix}")
    page.fill("#panel-5 textarea[name=body]", "How do I download an invoice?")
    page.fill("#panel-5 input[name=channel]", "portal")
    clear_toasts()
    page.click("#panel-5 button[type=submit]")
    toast = newest_toast()
    audit.check("portal support ticket reports success", "submitted" in toast.lower(), toast)

    # ---- Audit CSV export -------------------------------------------------- #
    # Run on its own page: a download opening in this session makes the rest of
    # the flow timing-sensitive, and the download is not worth that coupling.
    export_context = page.context.browser.new_context(viewport={"width": 1280, "height": 900})
    export_page = export_context.new_page()
    export_page.goto(base + "/app", wait_until="networkidle")
    export_page.fill("#login-form input[name=email]", ROOT_EMAIL)
    export_page.fill("#login-form input[name=password]", ROOT_PASSWORD)
    export_page.click("#login-form button[type=submit]")
    export_page.wait_for_selector("#app-shell", state="visible", timeout=10000)
    export_page.click("#tabs .tab:has-text('Admin')")
    export_page.wait_for_selector("#panel-5 button:has-text('Export CSV')", timeout=10000)
    with export_page.expect_download(timeout=15000) as download_info:
        export_page.click("#panel-5 button:has-text('Export CSV')")
    audit.check("audit CSV downloads",
                download_info.value.suggested_filename.endswith(".csv"),
                download_info.value.suggested_filename)
    audit.check("the page stays on the app while downloading", export_page.url.endswith("/app"), export_page.url)
    export_context.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", help="audit an already running server instead of booting one")
    parser.add_argument("--chrome", help="Chromium binary to launch")
    parser.add_argument("--headful", action="store_true", help="show the browser window")
    parser.add_argument("--keep", action="store_true", help="keep the throwaway database directory")
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "Playwright is not installed for this interpreter.\n"
            "Run:\n  uv run --with playwright python scripts/browser_audit.py\n"
            "or install it first:\n  .venv/bin/pip install playwright",
            file=sys.stderr,
        )
        return 2

    audit = Audit()
    data_dir = Path(tempfile.mkdtemp(prefix="mh-ui-audit-"))
    suffix = time.strftime("%H%M%S")
    server = None
    base_url = args.base_url

    if base_url is None:
        port = free_port()
        base_url = f"http://127.0.0.1:{port}"
        print(f"booting API on {base_url} with throwaway databases in {data_dir}")
        server = start_server(data_dir, port)

    client = Client(base_url)
    chrome = resolve_chrome(args.chrome)
    if chrome:
        print(f"using Chromium at {chrome}")

    reset_password = f"Phase4Reset!{suffix}"
    context = None
    try:
        if not client.wait_ready():
            print("the API did not become ready; see the server log", file=sys.stderr)
            if server is not None and (data_dir / "server.log").exists():
                print((data_dir / "server.log").read_text()[-2000:], file=sys.stderr)
            return 1

        # Seed: the owner creates the tenant, a company-scoped operator creates
        # the records that require a company scope (meetings, invoices, ...).
        root = client.login(ROOT_EMAIL, ROOT_PASSWORD)["token"]
        company = client.call("POST", "/api/companies", root, {
            "name": f"Northwind Media {suffix}", "region": "West", "industry": "Retail",
        })
        scoped_email = f"scoped{suffix}@local"
        client.call("POST", "/api/auth/register", root, {
            "email": scoped_email, "password": ROOT_PASSWORD, "name": "Scoped Admin",
            "role": "admin", "company_id": company["id"],
        })
        scoped = client.login(scoped_email, ROOT_PASSWORD)["token"]
        prospect = client.call("POST", "/api/prospects", scoped, {
            "company_id": company["id"], "company_name": f"Northwind Media {suffix}",
            "industry": "Retail", "region": "West", "contact_name": "Ada Lane",
            "contact_email": "ada@northwind.example", "contact_channel": "email",
        })
        client.call("PUT", f"/api/prospects/{prospect['id']}", scoped, {
            "opt_out": False, "channel_permission_status": "granted",
            "contact_channel": "email", "lead_status": "contacted",
        })
        client.call("POST", "/api/meetings", scoped, {
            "prospect_id": prospect["id"], "title": f"Kickoff {suffix}",
            "scheduled_at": "2026-12-10T10:00:00+05:30", "timezone": "Asia/Kolkata",
        })
        proposal = client.call("POST", "/api/proposals", scoped, {
            "prospect_id": prospect["id"], "title": f"Pilot retainer {suffix}",
        })
        client.call("POST", "/api/invoices", scoped, {
            "proposal_id": proposal["id"], "amount": 50000, "currency": "INR", "status": "PENDING",
        })
        client.call("POST", "/api/support-tickets", scoped, {
            "subject": f"Portal access {suffix}", "body": "Cannot see invoices",
            "priority": "high", "channel": "email",
        })
        # Jobs are tenant-scoped, and an install-wide admin only lists unowned
        # jobs, so this one is queued by the owner to appear in that view.
        client.call("POST", "/api/jobs", root, {
            "job_type": "discover_leads",
            "payload": {"geography": "West", "bbox": "1,2,3,4", "filters": [], "max_results": 5},
        })
        client.call("POST", f"/api/outreach-drafts/{prospect['id']}", scoped, {
            "subject": "Quick intro", "channel": "email",
            "content": "Hello Ada, would a short call help?",
        })

        csv_path = data_dir / f"leads-{suffix}.csv"
        csv_path.write_text(
            CSV_HEADER
            + f"Cedarline Foods {suffix},Maharashtra,food processing,https://cedarline.example/about,"
              "2026-01-15T09:00:00Z,verified,Meera Rao,Head of Marketing,email,"
              "meera@cedarline.example,granted,Regional match and retail category fit,false,Imported via audit\n"
            + f"Blue Harbor {suffix},Maharashtra,logistics,https://blueharbor.example/team,"
              "2026-01-15T09:10:00Z,verified,Arun Shah,Ops Lead,email,"
              "arun@blueharbor.example,granted,Regional match and logistics fit,false,Imported via audit\n",
            encoding="utf-8",
        )

        with sync_playwright() as playwright:
            launch_kwargs = {"headless": not args.headful, "args": ["--no-sandbox"]}
            if chrome:
                launch_kwargs["executable_path"] = chrome
            try:
                browser = playwright.chromium.launch(**launch_kwargs)
            except Exception as error:  # noqa: BLE001 - reported, not swallowed
                if "Executable doesn't exist" in str(error):
                    print(
                        "No Chromium binary was found for Playwright.\n"
                        "Install one with:\n  .venv/bin/playwright install chromium\n"
                        "or point the audit at a browser with --chrome / MEDIA_HOUSE_CHROME.",
                        file=sys.stderr,
                    )
                    return 2
                raise
            context = browser.new_context(viewport={"width": 1440, "height": 960})
            page = context.new_page()
            console_errors: list[str] = []
            page_errors: list[str] = []
            page.on("console", lambda message: console_errors.append(f"{message.type}: {message.text}")
                    if message.type == "error" else None)
            page.on("pageerror", lambda error: page_errors.append(str(error)))

            run_audit(page, client, audit, csv_path, suffix, company, scoped_email,
                      reset_password, page_errors)

            # Chromium logs every non-2xx fetch as a console error; the only
            # expected ones come from the two deliberate 401 checks above.
            expected = [entry for entry in console_errors if "status of 401" in entry]
            unexpected = [entry for entry in console_errors if "status of 401" not in entry]
            audit.check(f"console noise limited to {len(expected)} deliberate 401s", len(expected) == 2,
                        len(expected))
            audit.check("no unexpected console errors", not unexpected, "; ".join(unexpected[:4]))
            audit.check("no uncaught page errors", not page_errors, "; ".join(page_errors[:4]))
            browser.close()
    finally:
        if context is not None:
            try:
                context.browser.close()
            except Exception:
                pass
        if server is not None:
            stop_server(server)

    if args.keep:
        print(f"kept throwaway data in {data_dir}")
    else:
        shutil.rmtree(data_dir, ignore_errors=True)
    return audit.summary()


if __name__ == "__main__":
    sys.exit(main())
