import { setupSession, setupTabs } from "./auth.js";
import { api, badge, clear, el, empty, formValues, loading, showError, status, table } from "./common.js";

// The session endpoint does not report a client scope, so the portal takes the
// client id from ?client_id= (or asks for it) and scopes every portal request.
const CLIENT_PARAM = "client_id";

setupSession({
  surface: "portal",
  onSignedIn: async () => {
    const clientId = currentClientId();
    if (clientId) setupTabs(portalTabs(clientId));
    else renderClientPrompt();
  },
});

function currentClientId() {
  const value = new URLSearchParams(window.location.search).get(CLIENT_PARAM);
  return value && /^\d+$/.test(value.trim()) ? value.trim() : "";
}

function renderClientPrompt() {
  const tabs = document.getElementById("tabs");
  const panels = document.getElementById("tab-panels");
  clear(tabs);
  clear(panels);
  const form = el("form", { class: "form-grid", onsubmit: (event) => {
    event.preventDefault();
    const value = String(formValues(event.target).client_id || "").trim();
    if (!/^\d+$/.test(value)) { status("Client ID must be a whole number.", "error"); return; }
    history.replaceState(null, "", `?${CLIENT_PARAM}=${encodeURIComponent(value)}`);
    setupTabs(portalTabs(value));
    status("Client scope set.", "success");
  } }, [
    el("label", {}, ["Client ID", el("input", { name: "client_id", type: "number", min: "1", required: true })]),
    el("div", { class: "row" }, [el("button", { class: "button primary", type: "submit", text: "Open portal" })]),
  ]);
  panels.appendChild(el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [el("h2", { text: "Client scope" })]),
    el("p", { class: "muted", text: "Enter the client ID your Media House contact gave you. It is kept in this page's URL only." }),
    form,
  ]));
}

function portalTabs(clientId) {
  return [
    resourceTab("Prospects", clientPath("/api/portal/prospects", clientId), ["id", "company_name", "lead_status", "region"]),
    resourceTab("Proposals", clientPath("/api/portal/proposals", clientId), ["id", "title", "status"]),
    resourceTab("Invoices", clientPath("/api/portal/invoices", clientId), ["id", "proposal_id", "amount", "currency", "status"]),
    resourceTab("Requirements", clientPath("/api/portal/requirements", clientId), ["id", "document_version", "status"]),
    resourceTab("Outages", clientPath("/api/portal/outages", clientId), ["id", "subject", "status", "created_at"]),
    supportTab(clientId),
  ];
}

function clientPath(path, clientId) {
  return `${path}?${CLIENT_PARAM}=${encodeURIComponent(clientId)}`;
}

function resourceTab(title, path, cols) {
  return {
    title,
    render(panel) {
      clear(panel).appendChild(loading());
      api(path).then((rows) => {
        const list = Array.isArray(rows) ? rows : rows.items || [];
        clear(panel);
        panel.appendChild(el("section", { class: "panel" }, [
          el("div", { class: "section-head" }, [el("h2", { text: title })]),
          list.length ? table(cols.map(label), list, (name, row) => cell(cols, name, row)) : empty(`No ${title.toLowerCase()} available.`),
        ]));
      }).catch((error) => { clear(panel); showError(error); });
    },
  };
}

function cell(cols, name, row) {
  const key = cols.find((c) => label(c) === name) || name;
  const value = row[key];
  if (String(key).includes("status")) return badge(value);
  return value ?? "—";
}

function supportTab(clientId) {
  return {
    title: "Support",
    render(panel) {
      clear(panel);
      const form = el("form", { class: "stack", onsubmit: async (e) => {
        e.preventDefault();
        try {
          // The support router derives the company from the signed-in account.
          await api("/api/support-tickets", { method: "POST", body: JSON.stringify(formValues(e.target)) });
          e.target.reset();
          status("Support ticket submitted.", "success");
        } catch (error) { showError(error); }
      } }, [
        el("label", {}, ["Subject", el("input", { name: "subject", required: true })]),
        el("label", {}, ["Body", el("textarea", { name: "body", required: true })]),
        el("label", {}, ["Priority", el("select", { name: "priority" }, ["low", "medium", "high", "urgent"].map((v) => el("option", { value: v, text: v })))]),
        el("label", {}, ["Channel", el("input", { name: "channel", required: true, placeholder: "email, phone, portal..." })]),
        el("button", { class: "button primary", type: "submit", text: "Submit ticket" }),
      ]);
      panel.appendChild(el("section", { class: "panel" }, [
        el("div", { class: "section-head" }, [el("h2", { text: "Support" }), el("span", { class: "muted", text: `Client #${clientId}` })]),
        form,
      ]));
    },
  };
}

function label(key) { return key.replace(/_/g, " "); }
