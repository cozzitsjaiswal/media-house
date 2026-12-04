import { api, apiText, actionButton, applyPage, badge, clear, downloadText, el, empty, formValues, loading, pager, showError, status, table, withCursor } from "../common.js";

export function renderAdmin(panel, currentUser) {
  clear(panel);
  const currentId = currentUser && currentUser.id !== undefined ? currentUser.id : null;
  panel.append(companiesSection(), usersSection(currentId), auditSection());
}

function companiesSection() {
  const target = el("div");
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [el("h2", { text: "Companies" }), actionButton("Refresh", load, "button ghost")]),
    target,
    el("form", { class: "form-grid", onsubmit: async (e) => {
      e.preventDefault();
      try { await api("/api/companies", { method: "POST", body: JSON.stringify(formValues(e.target)) }); e.target.reset(); status("Company created.", "success"); load(); }
      catch (error) { showError(error); }
    } }, [label("name", "Name", true), label("region", "Region", true), label("industry", "Industry", true), label("website", "Website"), label("normalized_domain", "Normalized domain"), el("div", { class: "row" }, [el("button", { class: "button primary", type: "submit", text: "Create company" })])]),
  ]);
  async function load() {
    clear(target).appendChild(loading());
    try {
      const rows = await api("/api/companies");
      const list = Array.isArray(rows) ? rows : rows.items || [];
      clear(target).appendChild(list.length ? table(["id", "name", "region", "industry"], list, (name, row) => row[name] ?? "—") : empty("No companies."));
    } catch (error) { clear(target); showError(error); }
  }
  load();
  return section;
}

function usersSection(currentId) {
  const target = el("div");
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [el("h2", { text: "Users" }), actionButton("Refresh", load, "button ghost")]),
    target,
    inviteForm(load),
  ]);
  async function load() {
    clear(target).appendChild(loading());
    try {
      const rows = await api("/api/auth/users");
      const list = Array.isArray(rows) ? rows : rows.items || [];
      clear(target).appendChild(list.length ? table(["email", "role", "active", "actions"], list, (name, row) => userCell(name, row, load, currentId)) : empty("No users."));
    } catch (error) { clear(target); showError(error); }
  }
  load();
  return section;
}

function userCell(name, row, reload, currentId) {
  if (name === "email") return row.email;
  if (name === "role") return badge(row.role);
  // The users endpoint reports the boolean `active` flag.
  if (name === "active") return badge(row.active === false ? "deactivated" : "active");
  // Roles are admin/operator/viewer; client accounts are not assignable.
  const role = el("select", {}, ["admin", "operator", "viewer"].map((r) => el("option", { value: r, text: r, selected: r === row.role })));
  // The API refuses to change your own role or activation state, so the row
  // for the signed-in account only offers the actions it can accept.
  if (currentId !== null && row.id === currentId) {
    return el("div", { class: "row" }, [
      actionButton("Unlock", async () => { try { await api(`/api/auth/users/${row.id}/unlock-login`, { method: "POST" }); status("Login unlocked.", "success"); reload(); } catch (e) { showError(e); } }),
    ]);
  }
  return el("div", { class: "row" }, [
    role,
    actionButton("Role", async () => { try { await api(`/api/auth/users/${row.id}/role`, { method: "PATCH", body: JSON.stringify({ role: role.value }) }); status("Role updated.", "success"); reload(); } catch (e) { showError(e); } }),
    actionButton(row.active === false ? "Reactivate" : "Deactivate", async () => {
      const path = row.active === false ? "reactivate" : "deactivate";
      try { await api(`/api/auth/users/${row.id}/${path}`, { method: "POST" }); status("User updated.", "success"); reload(); } catch (e) { showError(e); }
    }),
    actionButton("Unlock", async () => { try { await api(`/api/auth/users/${row.id}/unlock-login`, { method: "POST" }); status("Login unlocked.", "success"); reload(); } catch (e) { showError(e); } }),
  ]);
}

function inviteForm(reload) {
  return el("form", { class: "form-grid", onsubmit: async (e) => {
    e.preventDefault();
    try { await api("/api/auth/invitations", { method: "POST", body: JSON.stringify(formValues(e.target)) }); e.target.reset(); status("Invitation created.", "success"); reload(); }
    catch (error) { showError(error); }
  } }, [
    label("email", "Invite email", true),
    label("name", "Name", true),
    // Invitations accept operator or viewer only.
    el("label", {}, ["Role", el("select", { name: "role" }, ["operator", "viewer"].map((r) => el("option", { value: r, text: r })))]),
    label("company_id", "Company ID"),
    el("div", { class: "row" }, [el("button", { class: "button primary", type: "submit", text: "Invite user" })]),
  ]);
}

function auditSection() {
  const target = el("div");
  const state = { cursor: null, nextCursor: null, hasMore: false, limit: 25, history: [null] };
  const page = pager(state, load);
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [el("h2", { text: "Auth audit" }), el("div", { class: "row" }, [actionButton("Refresh", () => { state.cursor = null; state.history = [null]; load(); }, "button ghost"), actionButton("Export CSV", exportCsv, "button")])]),
    target, page,
  ]);
  async function load() {
    clear(target).appendChild(loading());
    try {
      const data = await api(withCursor("/api/auth/audit", state));
      const rows = applyPage(state, data);
      // Audit rows carry the event time, action and actor.
      clear(target).appendChild(rows.length ? table(["occurred_at", "action", "actor"], rows, (name, row) => row[name] ?? "—") : empty("No audit events."));
      page.refresh();
    } catch (error) { clear(target); showError(error); }
  }
  async function exportCsv() {
    try { const { text, filename } = await apiText("/api/auth/audit?format=csv&limit=500"); downloadText(text, filename); status("Audit CSV exported.", "success"); }
    catch (error) { showError(error); }
  }
  load();
  return section;
}

function label(name, text, required = false) {
  return el("label", {}, [text, el("input", { name, required: required || undefined })]);
}
