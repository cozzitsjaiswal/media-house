import { api, apiText, actionButton, applyPage, badge, clear, confirmAction, downloadText, el, empty, formValues, notify, pager, panel, showError, skeleton, table, withCursor } from "../common.js";

export function renderAdmin(panel_, currentUser) {
  clear(panel_);
  const currentId = currentUser && currentUser.id !== undefined ? currentUser.id : null;
  panel_.append(
    companiesSection(),
    usersSection(currentId),
    sessionsSection(),
    auditSection(),
  );
}

// ---------- Companies ----------

function companiesSection() {
  const target = el("div", {}, [skeleton(3)]);
  const editor = el("div");
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [
      el("div", {}, [el("h2", { text: "Companies" }), el("div", { class: "sub", text: "Edit a row inline, then save" })]),
      actionButton("Refresh", load, "button ghost"),
    ]),
    editor,
    target,
    el("details", {}, [
      el("summary", { class: "link-button", text: "New company" }),
      el("div", { class: "details-body" }, [
        el("form", { class: "form-grid", onsubmit: async (e) => {
          try {
            await api("/api/companies", { method: "POST", body: JSON.stringify(formValues(e.target)) });
            e.target.reset(); notify("Company created.", "success", "Companies"); load();
          } catch (error) { showError(error); }
        } }, [
          label("name", "Name", true), label("region", "Region", true), label("industry", "Industry", true),
          label("website", "Website"), label("normalized_domain", "Normalized domain"),
          el("div", { class: "row span-2" }, [el("button", { class: "button primary", type: "submit", text: "Create company" })]),
        ]),
      ]),
    ]),
  ]);
  async function load() {
    clear(target).appendChild(skeleton(3));
    try {
      const rows = await api("/api/companies");
      const list = Array.isArray(rows) ? rows : rows.items || [];
      clear(target).appendChild(list.length
        ? table(["id", "name", "region", "industry", "actions"], list, (name, row) => companyCell(name, row, load, editor))
        : empty("Create the first company to start assigning prospects.", "No companies"));
    } catch (error) { clear(target); showError(error); }
  }
  load();
  return section;
}

function companyCell(name, row, reload, holder) {
  if (name === "actions") {
    return actionButton("Edit", () => {
      const nameField = el("input", { value: row.name || "" });
      const region = el("input", { value: row.region || "" });
      const industry = el("input", { value: row.industry || "" });
      const editor = el("div", { class: "row-editor" }, [
        el("div", { class: "form-grid" }, [
          el("label", {}, ["Name", nameField]), el("label", {}, ["Region", region]), el("label", {}, ["Industry", industry]),
          el("div", { class: "row" }, [
            el("button", { class: "button primary small", type: "button", text: "Save", onclick: async () => {
              try {
                await api(`/api/companies/${row.id}`, { method: "PUT", body: JSON.stringify({ name: nameField.value, region: region.value, industry: industry.value }) });
                notify("Company updated.", "success", "Companies"); reload();
              } catch (error) { showError(error); }
            } }),
            el("button", { class: "button ghost small", type: "button", text: "Cancel", onclick: () => editor.remove() }),
          ]),
        ]),
      ]);
      clear(holder).appendChild(editor);
      nameField.focus();
    });
  }
  return row[name] ?? "—";
}

// ---------- Users ----------

function usersSection(currentId) {
  const target = el("div", {}, [skeleton(3)]);
  // A minted reset link is a credential shown once, so it gets its own box
  // above the table instead of a toast that would fade with the token in it.
  const resetTarget = el("div", { id: "reset-link-region" });
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [
      el("div", {}, [el("h2", { text: "Users" }), el("div", { class: "sub", text: "Roles, activation, login locks and password resets" })]),
      actionButton("Refresh", load, "button ghost"),
    ]),
    resetTarget,
    target,
    el("details", {}, [
      el("summary", { class: "link-button", text: "Invite user" }),
      el("div", { class: "details-body" }, [inviteForm(load)]),
    ]),
  ]);
  async function load() {
    clear(target).appendChild(skeleton(3));
    try {
      const rows = await api("/api/auth/users");
      const list = Array.isArray(rows) ? rows : rows.items || [];
      clear(target).appendChild(list.length
        ? table(["email", "role", "status", "actions"], list, (name, row) => userCell(name, row, load, currentId, resetTarget))
        : empty("Invite your first teammate.", "No users"));
    } catch (error) { clear(target); showError(error); }
  }
  load();
  return section;
}

function userCell(name, row, reload, currentId, resetTarget) {
  if (name === "email") return row.email;
  if (name === "role") return badge(row.role, "brand");
  // The users endpoint reports the boolean `active` flag.
  if (name === "status") return badge(row.active === false ? "deactivated" : "active");
  const self = currentId !== null && row.id === currentId;
  const unlock = actionButton("Unlock", async () => {
    try {
      await api(`/api/auth/users/${row.id}/unlock-login`, { method: "POST" });
      notify("Login unlocked.", "success", "Users"); reload();
    } catch (e) { showError(e); }
  });
  // The API refuses to change your own role or activation state, so the row
  // for the signed-in account only offers the actions it can accept.
  if (self) return el("div", { class: "row" }, [unlock]);

  // Roles are admin/operator/viewer; client accounts are not assignable.
  const role = el("select", {}, ["admin", "operator", "viewer"].map((r) => el("option", { value: r, text: r, selected: r === row.role })));
  return el("div", { class: "row" }, [
    role,
    actionButton("Role", async () => {
      try {
        await api(`/api/auth/users/${row.id}/role`, { method: "PATCH", body: JSON.stringify({ role: role.value }) });
        notify("Role updated.", "success", "Users"); reload();
      } catch (e) { showError(e); }
    }),
    actionButton(row.active === false ? "Reactivate" : "Deactivate", async () => {
      const deactivating = row.active !== false;
      if (deactivating) {
        const ok = await confirmAction({
          title: "Deactivate this user?",
          message: "They will be signed out and cannot sign in until reactivated.",
          detail: row.email, confirmLabel: "Deactivate", danger: true,
        });
        if (!ok) return;
      }
      const path = deactivating ? "deactivate" : "reactivate";
      try {
        await api(`/api/auth/users/${row.id}/${path}`, { method: "POST" });
        notify(deactivating ? "User deactivated." : "User reactivated.", "success", "Users"); reload();
      } catch (e) { showError(e); }
    }, row.active === false ? "button small" : "button small danger"),
    unlock,
    actionButton("Reset password", () => resetPasswordLink(row, resetTarget, reload), "button small"),
  ]);
}

// Ask for a reset, then mint the single-use link the operator hands over. The
// two calls are the documented flow: the request id is not a credential, and
// only an install-wide administrator can turn it into a link.
async function resetPasswordLink(row, holder, reload) {
  const ok = await confirmAction({
    title: "Reset this user's password?",
    message: "Their live sessions are revoked and a single-use link is minted for handover.",
    detail: row.email, confirmLabel: "Create reset link",
  });
  if (!ok) return;
  try {
    const request = await api(`/api/auth/users/${row.id}/password-reset`, { method: "POST" });
    const minted = await api(`/api/auth/password-resets/${request.reset_id}/link`, { method: "POST" });
    const url = `${window.location.origin}/app?reset=${encodeURIComponent(minted.token)}`;
    clear(holder).appendChild(resetLinkCard(row, url, minted.expires_at));
    notify("Password reset link minted.", "success", "Users");
    reload();
  } catch (error) { showError(error); }
}

function resetLinkCard(row, url, expiresAt) {
  const field = el("input", { class: "link-field", value: url, readonly: "readonly", "aria-label": "Password reset link" });
  const copy = actionButton("Copy link", async () => {
    try {
      await navigator.clipboard.writeText(url);
      notify("Reset link copied.", "success", "Users");
    } catch {
      field.focus(); field.select();
      notify("Select the link and copy it.", "info", "Users");
    }
  }, "button small");
  return el("div", { class: "reset-link", id: "reset-link" }, [
    el("div", { class: "section-head" }, [el("div", {}, [
      el("h3", { text: `Reset link for ${row.email}` }),
      el("div", { class: "sub", text: `Single use, expires ${expiresAt}. Minting another link replaces this one.` }),
    ])]),
    el("div", { class: "row" }, [field, copy]),
  ]);
}

function inviteForm(reload) {
  return el("form", { class: "form-grid", onsubmit: async (e) => {
    try {
      await api("/api/auth/invitations", { method: "POST", body: JSON.stringify(formValues(e.target)) });
      e.target.reset(); notify("Invitation created.", "success", "Users"); reload();
    } catch (error) { showError(error); }
  } }, [
    label("email", "Invite email", true),
    label("name", "Name", true),
    // Invitations accept operator or viewer only.
    el("label", {}, ["Role", el("select", { name: "role" }, ["operator", "viewer"].map((r) => el("option", { value: r, text: r })))]),
    label("company_id", "Company ID"),
    el("div", { class: "row span-2" }, [el("button", { class: "button primary", type: "submit", text: "Send invitation" })]),
  ]);
}

// ---------- Sessions ----------

function sessionsSection() {
  const target = el("div", {}, [skeleton(3)]);
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [
      el("div", {}, [el("h2", { text: "Live sessions" }), el("div", { class: "sub", text: "Revoke a session to sign that device out" })]),
      actionButton("Refresh", load, "button ghost"),
    ]),
    target,
  ]);
  async function load() {
    clear(target).appendChild(skeleton(3));
    try {
      const rows = await api("/api/auth/sessions");
      const list = Array.isArray(rows) ? rows : rows.items || [];
      clear(target).appendChild(list.length
        ? table(["id", "user", "created_at", "expires_at", "client", "actions"], list, (name, row) => {
          if (name === "user") return row.user_email || `user ${row.user_id}`;
          if (name === "client") return [row.ip, row.user_agent].filter(Boolean).join(" · ") || "—";
          if (name !== "actions") return row[name] ?? "—";
          return actionButton("Revoke", async () => {
            const ok = await confirmAction({
              title: "Revoke this session?",
              message: "The device using it will be signed out immediately.",
              detail: `Session #${row.id} · user ${row.user_id}`, confirmLabel: "Revoke", danger: true,
            });
            if (!ok) return;
            try {
              await api(`/api/auth/sessions/${row.id}/revoke`, { method: "POST" });
              notify("Session revoked.", "success", "Sessions"); load();
            } catch (error) { showError(error); }
          }, "button small danger");
        })
        : empty("No live sessions.", "No sessions"));
    } catch (error) { clear(target); showError(error); }
  }
  load();
  return section;
}

// ---------- Audit ----------

function auditSection() {
  const target = el("div", {}, [skeleton(4)]);
  const state = { cursor: null, nextCursor: null, hasMore: false, limit: 25, history: [null] };
  const page = pager(state, load);
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [
      el("div", {}, [el("h2", { text: "Auth audit" }), el("div", { class: "sub", text: "Every authentication event" })]),
      el("div", { class: "row" }, [
        actionButton("Refresh", () => { state.cursor = null; state.history = [null]; load(); }, "button ghost"),
        actionButton("Export CSV", exportCsv, "button"),
      ]),
    ]),
    target, page,
  ]);
  async function load() {
    clear(target).appendChild(skeleton(4));
    try {
      const data = await api(withCursor("/api/auth/audit", state));
      const rows = applyPage(state, data);
      // Audit rows carry the event time, action and actor.
      clear(target).appendChild(rows.length
        ? table(["occurred_at", "action", "actor"], rows, (name, row) => name === "action" ? badge(row[name], "brand") : (row[name] ?? "—"))
        : empty("No audit events.", "Nothing recorded yet"));
      page.refresh();
    } catch (error) { clear(target); showError(error); }
  }
  async function exportCsv() {
    try {
      const { text, filename } = await apiText("/api/auth/audit?format=csv&limit=500");
      downloadText(text, filename);
      notify("Audit CSV exported.", "success", "Audit");
    } catch (error) { showError(error); }
  }
  load();
  return section;
}

function label(name, text, required = false) {
  return el("label", {}, [text, el("input", { name, required: required || undefined })]);
}
