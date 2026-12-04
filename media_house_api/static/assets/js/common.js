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
    if (response.status === 401) {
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
    else if (key.startsWith("on") && typeof value === "function") {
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

export function status(message, kind = "info") {
  const target = document.getElementById("global-status");
  if (!target) return;
  clear(target);
  if (!message) { target.hidden = true; return; }
  target.hidden = false;
  target.dataset.kind = kind;
  target.appendChild(document.createTextNode(message));
}

export function describeError(error) {
  const parts = [error.message || "Request failed"];
  if (error.retryAfter !== null && error.retryAfter !== undefined) {
    parts.push(`Retry after ${error.retryAfter} seconds.`);
  }
  if ([401, 403, 404, 429].includes(error.status)) {
    parts.push(`(HTTP ${error.status}${error.code ? ` ${error.code}` : ""})`);
  }
  return parts.join(" ");
}

export function showError(error) {
  status(describeError(error), "error");
}

export function loading(message = "Loading…") {
  // Do not touch #global-status here: a reload usually follows a status() call
  // ("CSV import completed."), and clearing the shared line would wipe it
  // before the user could read it.
  return el("div", { class: "loading", text: message });
}

export function empty(message = "No records yet.") {
  return el("div", { class: "empty", text: message });
}

const GOOD = new Set(["active", "ok", "succeeded", "sent", "delivered", "paid", "approved", "accepted", "resolved", "completed", "verified", "granted"]);
const BAD = new Set(["failed", "dead_letter", "bounced", "blocked", "cancelled", "rejected", "opted_out", "suppressed", "invalid", "closed"]);
const WARN = new Set(["queued", "running", "retry", "dry_run", "pending", "draft", "pending_approval", "scheduled", "assigned", "expired", "revoked", "deactivated"]);

export function badge(value) {
  const text = value === null || value === undefined || value === "" ? "unknown" : String(value);
  const normalized = text.toLowerCase().replace(/[\s-]+/g, "_");
  const tone = GOOD.has(normalized) ? "good" : BAD.has(normalized) ? "bad" : WARN.has(normalized) ? "warn" : "";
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
