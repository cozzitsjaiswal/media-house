import { api, actionButton, badge, clear, el, empty, formValues, kpi, notify, panel, showError, skeleton, table } from "../common.js";

const LEAD_STATUSES = ["new","researched","qualified","approved_to_contact","contacted","replied","meeting_booked","proposal_draft","proposal_sent","negotiation","won","lost","nurture","opted_out","suppressed","blocked","withdrawn","unknown","discovery_complete","draft_ready","outreach_draft"];

export function renderProspects(panel_) {
  clear(panel_);
  const state = { status: "", search: "" };
  const listTarget = el("div", {}, [skeleton(6)]);
  // The import endpoint reports what it changed; keep it on screen so the
  // operator can check the counts without reading a toast before it fades.
  const importResult = el("div", { class: "import-result", id: "import-result", hidden: true });

  const filterForm = el("form", { class: "filters", onsubmit: (e) => {
    e.preventDefault();
    const data = new FormData(filterForm);
    state.status = data.get("status") || "";
    state.search = String(data.get("search") || "").trim().toLowerCase();
    load();
  } }, [
    el("label", {}, ["Status", el("select", { name: "status" }, [el("option", { value: "", text: "All statuses" }), ...LEAD_STATUSES.map((s) => el("option", { value: s, text: s.replace(/_/g, " ") }))])]),
    el("label", {}, ["Search", el("input", { name: "search", placeholder: "Company or contact", value: state.search })]),
    el("button", { class: "button", type: "submit", text: "Filter" }),
  ]);

  panel_.append(
    panel("Prospects", [filterForm, listTarget], [], "Filter by stage or search the loaded page"),
    panel("Create prospect", [createForm(load)], [], "Requires a company ID"),
    panel("CSV import", [importForm(load, importResult)], [], "Owner-level administrator; validated and imported atomically"),
    panel("Discovery & drafting jobs", [discoverForm(), actionButton("Enqueue prepare_outreach_drafts", onPrepareDrafts, "button")]),
  );
  load();

  async function load() {
    clear(listTarget).appendChild(skeleton(6));
    try {
      // GET /api/prospects returns a plain array (no cursor paging); the search
      // box filters client-side over the loaded page.
      const path = state.status ? `/api/prospects?status=${encodeURIComponent(state.status)}` : "/api/prospects";
      const rows = await api(path);
      const items = state.search ? rows.filter(matchesSearch) : rows;
      clear(listTarget);
      listTarget.appendChild(items.length
        ? table(["Company", "Status", "Contact", "Geography", "Actions"], items, (name, row) => renderCell(name, row, load))
        : empty(state.search || state.status ? "No prospects match this filter." : "Create a prospect or import a CSV to get started.", "No prospects"));
    } catch (error) { clear(listTarget); showError(error); }
  }

  function matchesSearch(row) {
    return [row.company_name, row.name, row.contact_name, row.contact_email, row.contact_phone, row.region, row.industry]
      .filter(Boolean).join(" ").toLowerCase().includes(state.search);
  }
}

function renderCell(name, row, reload) {
  if (name === "Company") return row.company_name || row.name || "—";
  if (name === "Status") return badge(row.lead_status);
  if (name === "Contact") return [row.contact_name, row.contact_channel, row.contact_email, row.contact_phone].filter((v) => v && v !== "unknown").join(" · ") || "—";
  if (name === "Geography") return row.region || "—";
  const select = el("select", {}, LEAD_STATUSES.map((s) => el("option", { value: s, text: s.replace(/_/g, " "), selected: s === row.lead_status })));
  const btn = actionButton("Update", async () => {
    try {
      await api(`/api/prospects/${row.id}/status`, { method: "POST", body: JSON.stringify({ lead_status: select.value }) });
      notify("Prospect status updated.", "success", "Prospect");
      reload();
    } catch (error) { showError(error); }
  });
  return el("div", { class: "row" }, [select, btn]);
}

function createForm(reload) {
  return el("form", { class: "form-grid wide", onsubmit: async (e) => {
    e.preventDefault();
    const body = formValues(e.target);
    if (body.company_id !== undefined) body.company_id = Number(body.company_id);
    try {
      await api("/api/prospects", { method: "POST", body: JSON.stringify(body) });
      e.target.reset(); notify("Prospect created.", "success", "Prospect"); reload();
    } catch (error) { showError(error); }
  } }, [
    labelInput("company_id", "Company ID", true, "number"),
    labelInput("company_name", "Company name", true),
    labelInput("industry", "Industry"), labelInput("region", "Region"),
    labelInput("contact_name", "Contact name"), labelInput("contact_channel", "Contact channel"),
    labelInput("contact_email", "Contact email"), labelInput("contact_phone", "Contact phone"),
    el("div", { class: "row span-2" }, [el("button", { class: "button primary", type: "submit", text: "Create prospect" })]),
  ]);
}

function importForm(reload, result) {
  return el("form", { class: "inline-form", onsubmit: async (e) => {
    e.preventDefault();
    const file = e.target.elements.file.files[0];
    if (!file) { notify("Choose a CSV file to import.", "error", "Import"); return; }
    const body = new FormData();
    body.append("file", file);
    try {
      const summary = await api("/api/leads/import", { method: "POST", body });
      e.target.reset();
      result.hidden = false;
      clear(result).appendChild(importSummary(summary, file.name));
      notify(importMessage(summary, file.name), "success", "Import");
      reload();
    } catch (error) { showError(error); }
  } }, [
    el("label", {}, ["CSV file", el("input", { type: "file", name: "file", accept: ".csv,text/csv", required: true })]),
    el("div", { class: "row" }, [el("button", { class: "button", type: "submit", text: "Import CSV" })]),
    result,
  ]);
}

// Counts reported by POST /api/leads/import.
function importSummary(summary, filename) {
  const cards = [
    ["Rows read", summary.rows_read],
    ["Companies created", summary.companies_created],
    ["Companies updated", summary.companies_updated],
    ["Prospects created", summary.prospects_created],
    ["Prospects updated", summary.prospects_updated],
    ["Evidence added", summary.source_evidence_added],
  ];
  return el("div", {}, [
    el("p", { class: "muted small", text: `Last import: ${filename}` }),
    el("div", { class: "kpis" }, cards.map(([label, value]) => kpi(label, value ?? 0))),
  ]);
}

function importMessage(summary, filename) {
  return `Imported ${summary.rows_read} rows from ${filename}: `
    + `${summary.prospects_created} prospects created, ${summary.prospects_updated} updated.`;
}

function discoverForm() {
  return el("form", { class: "form-grid", onsubmit: async (e) => {
    e.preventDefault();
    const data = formValues(e.target);
    const filters = String(data.filters || "").split(",").map((p) => p.trim()).filter(Boolean).map((p) => {
      const [key, ...rest] = p.split("="); return { key: (key || "").trim(), value: rest.join("=").trim() };
    }).filter((f) => f.key && f.value);
    try {
      await api("/api/jobs", { method: "POST", body: JSON.stringify({ job_type: "discover_leads", payload: { geography: data.geography, bbox: data.bbox, filters, max_results: Number(data.max_results || 25) } }) });
      notify("discover_leads job enqueued.", "success", "Job queued"); e.target.reset();
    } catch (error) { showError(error); }
  } }, [
    labelInput("geography", "Geography", true), labelInput("bbox", "BBox south,west,north,east", true),
    labelInput("filters", "Filters key=value,key=value", true), labelInput("max_results", "Max results", false, "number"),
    el("div", { class: "row span-2" }, [el("button", { class: "button", type: "submit", text: "Enqueue discover_leads" })]),
  ]);
}

async function onPrepareDrafts() {
  try {
    await api("/api/jobs", { method: "POST", body: JSON.stringify({ job_type: "prepare_outreach_drafts", payload: { limit: 25 } }) });
    notify("prepare_outreach_drafts job enqueued.", "success", "Job queued");
  } catch (error) { showError(error); }
}

function labelInput(name, label, required = false, type = "text") {
  return el("label", {}, [label, el("input", { name, type, required: required || undefined })]);
}
