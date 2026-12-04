const TOKEN_KEY = "media_house.bearer_token";
const unauthorizedListeners = new Set();

export class ApiFailure extends Error {
  constructor(status, code, message, retryAfter, detail) {
    super(message || `Request failed with status ${status}`);
    this.name = "ApiFailure";
    this.status = status;
    this.code = code || "";
    this.retryAfter = retryAfter;
    this.detail = detail;
  }
}

export function token() {
  return sessionStorage.getItem(TOKEN_KEY);
}

export function setToken(value) {
  sessionStorage.setItem(TOKEN_KEY, value);
}

export function clearSession() {
  sessionStorage.removeItem(TOKEN_KEY);
}

export function onUnauthorized(listener) {
  unauthorizedListeners.add(listener);
  return () => unauthorizedListeners.delete(listener);
}

function errorFrom(response, detail) {
  // API errors are wrapped as {"detail": {code, message}}; plain-text bodies
  // and already-unwrapped payloads are accepted too.
  const payload = detail && typeof detail === "object" && "detail" in detail ? detail.detail : detail;
  const code = payload && typeof payload === "object" ? payload.code : "";
  const message = payload && typeof payload === "object"
    ? payload.message
    : typeof payload === "string" ? payload : "";
  const retryHeader = response.headers.get("Retry-After");
  const retryAfter = retryHeader && /^\d+$/.test(retryHeader.trim()) ? Number(retryHeader) : null;
  return new ApiFailure(response.status, code, message, retryAfter, payload);
}

export async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (token()) headers.set("Authorization", `Bearer ${token()}`);
  if (options.body !== undefined && !(options.body instanceof FormData)) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(path, { ...options, headers });
  let detail = null;
  if (response.status !== 204) {
    const text = await response.text();
    if (text) {
      try { detail = JSON.parse(text); } catch { detail = text; }
    }
  }
  if (!response.ok) {
    // A 401 only means the session ended if we actually presented a token;
    // a rejected sign-in must not report "your session expired".
    if (response.status === 401 && headers.has("Authorization")) {
      clearSession();
      unauthorizedListeners.forEach((listener) => listener());
    }
    throw errorFrom(response, detail);
  }
  return detail;
}

export async function apiText(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (token()) headers.set("Authorization", `Bearer ${token()}`);
  const response = await fetch(path, { ...options, headers });
  if (!response.ok) {
    let detail = null;
    try { detail = await response.json(); } catch { detail = null; }
    if (response.status === 401) {
      clearSession();
      unauthorizedListeners.forEach((listener) => listener());
    }
    throw errorFrom(response, detail);
  }
  return { text: await response.text(), filename: fileNameFrom(response) };
}

function fileNameFrom(response) {
  const header = response.headers.get("Content-Disposition") || "";
  const match = /filename="?([^";]+)"?/i.exec(header);
  return match ? match[1] : "export.csv";
}

export function downloadText(text, filename, type = "text/csv;charset=utf-8") {
  const blob = new Blob([text], { type });
  const url = URL.createObjectURL(blob);
  const link = el("a", { href: url, download: filename });
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function el(tag, attributes = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = String(value);
    else if (key === "hidden") node.hidden = Boolean(value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key === "onsubmit" && typeof value === "function") {
      // Every form goes through here, so guard all of them at once: a double
      // click must not post the same mutation twice.
      node.addEventListener("submit", (event) => {
        event.preventDefault();
        const submit = node.querySelector('button[type="submit"]');
        busy(submit, () => value(event));
      });
    } else if (key === "onclick" && typeof value === "function") {
      node.addEventListener("click", () => busy(node, () => value()));
    } else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(typeof child === "string" || typeof child === "number"
      ? document.createTextNode(String(child)) : child);
  }
  return node;
}

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
  return node;
}

// The workspace banner and the sign-in banner live in different branches of
// the layout (one of them is always hidden), so write to the visible one.
function statusTarget() {
  const candidates = [
    document.getElementById("global-status"),
    document.getElementById("auth-status"),
  ].filter(Boolean);
  // Both banners start hidden themselves, so test their *ancestors*: whichever
  // banner is not inside a hidden branch of the layout is the one on screen.
  return candidates.find((node) => !node.parentElement?.closest("[hidden]")) || candidates[0] || null;
}

export function status(message, kind = "info") {
  const target = statusTarget();
  if (!target) return;
  clear(target);
  if (!message) {
    ["global-status", "auth-status"].forEach((id) => {
      const node = document.getElementById(id);
      if (node) { node.hidden = true; clear(node); }
    });
    return;
  }
  target.hidden = false;
  target.dataset.kind = kind;
  target.appendChild(document.createTextNode(message));
}

export function describeError(error) {
  // A dropped connection rejects fetch with a TypeError, not an ApiFailure.
  if (!(error instanceof ApiFailure) && error && error.name === "TypeError") {
    return "Could not reach the server. Check your connection and try again.";
  }
  const parts = [error.message || "Request failed"];
  if (error.retryAfter !== null && error.retryAfter !== undefined) {
    const unit = error.retryAfter === 1 ? "second" : "seconds";
    parts.push(`Try again in ${error.retryAfter} ${unit}.`);
  }
  // 4xx responses carry an actionable code; 5xx are already explained by the
  // server message, so only tag the client-error range.
  if (error.status >= 400 && error.status < 500) {
    parts.push(`(HTTP ${error.status}${error.code ? ` ${error.code}` : ""})`);
  }
  return parts.join(" ");
}

export function showError(error) {
  const text = describeError(error);
  // A 401 has already sent the user to the sign-in screen with an explanation
  // there; re-reporting it as a failed action would bury that message.
  if (error instanceof ApiFailure && error.status === 401) {
    toast(text, "error", "Signed out");
    return;
  }
  status(text, "error");
  notify(text, "error", "Action failed");
}

// ---------- Toasts ----------

function toastRegion() {
  let region = document.getElementById("toast-region");
  if (!region) {
    region = el("div", {
      id: "toast-region",
      class: "toast-region",
      role: "status",
      "aria-live": "polite",
      "aria-atomic": "false",
    });
    document.body.appendChild(region);
  }
  return region;
}

export function dismissToast(node) {
  if (!node || node.dataset.leaving) return;
  node.dataset.leaving = "true";
  node.classList.add("toast-leaving");
  setTimeout(() => node.remove(), 180);
}

export function toast(message, kind = "info", title = "") {
  const region = toastRegion();
  const body = el("div", { class: "toast-body" }, [
    title ? el("strong", { text: title }) : null,
    el("span", { text: message }),
  ]);
  const close = el("button", {
    type: "button", class: "toast-close", "aria-label": "Dismiss notification",
    text: "\u00d7",
  });
  const node = el("div", { class: "toast", dataset: { kind } }, [body, close]);
  close.addEventListener("click", () => dismissToast(node));
  region.appendChild(node);
  // Keep the region short; older messages fall off the top.
  while (region.children.length > 3) dismissToast(region.firstElementChild);
  const timer = setTimeout(() => dismissToast(node), kind === "error" ? 9000 : 5000);
  node.addEventListener("mouseenter", () => clearTimeout(timer));
  return node;
}

// Announce the outcome of a mutation: inline banner plus a toast, so the
// message is visible both next to the data and after a scroll.
export function notify(message, kind = "success", title = "") {
  status(message, kind);
  toast(message, kind, title);
}

// ---------- Confirm dialog ----------

export function confirmAction({ title, message, detail = "", confirmLabel = "Confirm", danger = false }) {
  return new Promise((resolve) => {
    const previouslyFocused = document.activeElement;
    let settled = false;

    const cancel = el("button", { type: "button", class: "button", text: "Cancel" });
    const confirm = el("button", {
      type: "button",
      class: danger ? "button danger solid" : "button primary",
      text: confirmLabel,
    });
    const dialog = el("div", {
      class: "dialog", role: "dialog", "aria-modal": "true",
      "aria-labelledby": "dialog-title", "aria-describedby": "dialog-body",
    }, [
      el("h2", { id: "dialog-title", text: title }),
      el("p", { id: "dialog-body", text: message }),
      detail ? el("div", { class: "dialog-detail", text: detail }) : null,
      el("div", { class: "dialog-actions" }, [cancel, confirm]),
    ]);
    const backdrop = el("div", { class: "dialog-backdrop" }, [dialog]);

    function close(result) {
      if (settled) return;
      settled = true;
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
      if (previouslyFocused && previouslyFocused.focus) previouslyFocused.focus();
      resolve(result);
    }
    function onKey(event) {
      if (event.key === "Escape") { event.preventDefault(); close(false); }
      // Simple focus trap: keep Tab inside the dialog.
      if (event.key === "Tab") {
        const focusable = [cancel, confirm];
        const index = focusable.indexOf(document.activeElement);
        event.preventDefault();
        const next = event.shiftKey ? (index <= 0 ? focusable[1] : focusable[0]) : (index === 1 ? focusable[0] : focusable[1]);
        next.focus();
      }
    }

    cancel.addEventListener("click", () => close(false));
    confirm.addEventListener("click", () => close(true));
    backdrop.addEventListener("mousedown", (event) => { if (event.target === backdrop) close(false); });
    document.addEventListener("keydown", onKey);
    document.body.appendChild(backdrop);
    (danger ? cancel : confirm).focus();
  });
}

// ---------- In-flight guard ----------

// Disable the control while its request runs so a double click cannot send two
// mutations, then restore it. The handler's error is reported by the caller.
export async function busy(button, handler) {
  if (!button || button.dataset.busy === "true") return undefined;
  button.dataset.busy = "true";
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  try {
    return await handler();
  } finally {
    button.dataset.busy = "";
    button.disabled = false;
    button.removeAttribute("aria-busy");
  }
}

export function loading(message = "Loading…") {
  // Do not touch #global-status here: a reload usually follows a status() call
  // ("CSV import completed."), and clearing the shared line would wipe it
  // before the user could read it.
  return el("div", { class: "loading", text: message });
}

// A table-shaped placeholder, so a slow load does not flash raw text where a
// table will appear.
export function skeleton(rows = 4) {
  return el("div", { class: "skeleton", "aria-hidden": "true" },
    Array.from({ length: rows }, () => el("div", { class: "skeleton-row" })));
}

export function empty(message = "No records yet.", title = "") {
  return el("div", { class: "empty" }, [
    title ? el("strong", { text: title }) : null,
    el("span", { text: message }),
  ]);
}

export function panel(title, children, actions = [], subtitle = "") {
  const head = el("div", { class: "section-head" }, [
    el("div", {}, [
      el("h2", { text: title }),
      subtitle ? el("div", { class: "sub", text: subtitle }) : null,
    ]),
    el("div", { class: "row" }, actions),
  ]);
  return el("section", { class: "panel" }, [head, ...[].concat(children)]);
}

export function kpi(label, value, note = "", tone = "") {
  return el("div", { class: "kpi", dataset: tone ? { tone } : {} }, [
    el("span", { class: "kpi-label", text: label }),
    el("strong", { text: value === null || value === undefined ? "—" : String(value) }),
    note ? el("span", { class: "kpi-note", text: note }) : null,
  ]);
}

const GOOD = new Set(["active", "ok", "succeeded", "sent", "delivered", "paid", "approved", "accepted", "resolved", "completed", "verified", "granted"]);
const BAD = new Set(["failed", "dead_letter", "bounced", "blocked", "cancelled", "rejected", "opted_out", "suppressed", "invalid", "closed"]);
const WARN = new Set(["queued", "running", "retry", "dry_run", "pending", "draft", "pending_approval", "scheduled", "assigned", "expired", "revoked", "deactivated"]);

export function badge(value, forceTone = "") {
  const text = value === null || value === undefined || value === "" ? "unknown" : String(value.replace(/_/g, " "));
  const normalized = String(value ?? "").toLowerCase().replace(/[\s-]+/g, "_");
  const tone = forceTone || (GOOD.has(normalized) ? "good" : BAD.has(normalized) ? "bad" : WARN.has(normalized) ? "warn" : "");
  return el("span", { class: "badge", dataset: { tone }, text });
}

export function field(label, value) {
  const text = value === null || value === undefined || value === "" ? "—" : String(value);
  return el("div", {}, [el("span", { class: "muted", text: `${label}: ` }), document.createTextNode(text)]);
}

export function table(columns, rows, renderCell) {
  const head = el("thead", {}, [el("tr", {}, columns.map((name) => el("th", { text: name })))]);
  const body = el("tbody", {}, rows.map((row) => el("tr", {}, columns.map((name, index) => {
    const cell = renderCell ? renderCell(name, row, index) : row[name];
    return el("td", { class: name === "actions" ? "actions" : "" }, [cell === null || cell === undefined ? "—" : cell]);
  }))));
  return el("div", { class: "table-wrap" }, [el("table", {}, [head, body])]);
}

export function pager(state, load) {
  const wrap = el("div", { class: "pagination" });
  const previous = el("button", { type: "button", class: "button ghost", text: "Previous" });
  const next = el("button", { type: "button", class: "button ghost", text: "Next" });
  const label = el("span", { class: "muted" });
  // Read the trail from state on every use: callers reset state.history when
  // they restart from the first page, so a captured array would go stale.
  function trail() {
    return Array.isArray(state.history) && state.history.length ? state.history : [null];
  }
  // Build the controls once and update them in place. Replacing the node from
  // a load callback would leave the displayed pager detached and frozen.
  function render() {
    previous.disabled = trail().length <= 1;
    next.disabled = !state.hasMore;
    label.textContent = `Page ${trail().length}`;
  }
  previous.addEventListener("click", () => {
    const pages = trail();
    if (pages.length <= 1) return;
    pages.pop();
    state.cursor = pages[pages.length - 1];
    load();
  });
  next.addEventListener("click", () => {
    if (!state.nextCursor) return;
    const pages = trail();
    state.cursor = state.nextCursor;
    pages.push(state.cursor);
    load();
  });
  wrap.append(previous, label, next);
  wrap.refresh = render;
  render();
  return wrap;
}

export function applyPage(state, page) {
  state.items = page.items || [];
  state.nextCursor = page.next_cursor || null;
  state.hasMore = Boolean(page.has_more);
  return state.items;
}

export function withCursor(path, state, extra = {}) {
  const url = new URL(path, window.location.origin);
  for (const [key, value] of Object.entries(extra)) {
    if (value !== null && value !== undefined && value !== "") url.searchParams.set(key, String(value));
  }
  if (state.cursor) url.searchParams.set("after", String(state.cursor));
  url.searchParams.set("limit", String(state.limit || 25));
  return `${url.pathname}${url.search}`;
}

export function formValues(form) {
  const result = {};
  for (const input of form.elements) {
    if (!input.name || input.disabled) continue;
    if (input.type === "checkbox") result[input.name] = input.checked;
    else if (input.value !== "") result[input.name] = input.value;
  }
  return result;
}

export function actionButton(label, handler, className = "button small") {
  return el("button", { type: "button", class: className, text: label, onclick: handler });
}

export function section(title, children, actions = []) {
  return el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [el("h2", { text: title }), el("div", { class: "row" }, actions)]),
    ...[].concat(children),
  ]);
}

export async function refreshSession() {
  const user = await api("/api/auth/me");
  return user;
}
