import { api, actionButton, badge, clear, el, empty, formValues, loading, showError, status, table } from "../common.js";

export function renderPipeline(panel) {
  clear(panel);
  const sections = [
    ["Meetings", "/api/meetings", ["id", "prospect_id", "title", "status", "scheduled_at"], meetingCreate],
    ["Client requirements", "/api/client-requirements", ["id", "prospect_id", "document_version", "status"], requirementCreate, (row, reload) => (row.status === "APPROVED" || row.status === "SUPERSEDED" ? "—" : actionButton("Approve", () => postAction(`/api/client-requirements/${row.id}/approve`, reload, "Requirement approved.")))],
    ["Proposals", "/api/proposals", ["id", "prospect_id", "title", "status"], proposalCreate, (row, reload) => (row.status === "APPROVED" ? "—" : actionButton("Approve", () => postAction(`/api/proposals/${row.id}/approve`, reload, "Proposal approved.")))],
    ["Invoices", "/api/invoices", ["id", "proposal_id", "amount", "currency", "status"], invoiceCreate, (row, reload) => row.status === "PENDING" ? el("div", { class: "row" }, [
      actionButton("Pay", () => postAction(`/api/invoices/${row.id}/pay`, reload, "Invoice marked paid.", {})),
      actionButton("Verify", () => postAction(`/api/invoices/${row.id}/verify`, reload, "Invoice verified.")),
    ]) : "—"],
    ["Support tickets", "/api/support-tickets", ["id", "subject", "priority", "status"], supportCreate],
    ["Renewals", "/api/renewals", ["id", "invoice_id", "proposal_id", "company_name", "expected_value", "currency", "status", "renewal_due"], renewalCreate],
  ];
  sections.forEach(([title, path, cols, create, action]) => panel.appendChild(resourceSection(title, path, cols, create, action)));
}

function resourceSection(title, path, cols, createFn, actionFn) {
  const target = el("div");
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [el("h2", { text: title }), actionButton("Refresh", load, "button ghost")]),
    target,
    el("details", {}, [el("summary", { text: "Create" }), createFn(load)]),
  ]);
  async function load() {
    clear(target).appendChild(loading());
    try {
      const list = await api(path);
      clear(target);
      const headers = [...cols.map((c) => c.replace(/_/g, " ")), ...(actionFn ? ["actions"] : [])];
      target.appendChild(list.length
        ? table(headers, list, (name, row, index) => {
          if (actionFn && name === "actions") return actionFn(row, load);
          const key = cols[index];
          const value = row[key];
          return /status/.test(key) ? badge(value) : (value ?? "—");
        })
        : empty(`No ${title.toLowerCase()} yet.`));
    } catch (error) { clear(target); showError(error); }
  }
  load();
  return section;
}

async function postAction(path, reload, message, body) {
  const options = { method: "POST" };
  // Some POST endpoints require a JSON object body; send one when asked.
  if (body !== undefined) options.body = JSON.stringify(body);
  try { await api(path, options); status(message, "success"); reload(); }
  catch (error) { showError(error); }
}

function form(createPath, fields, reload, build) {
  return el("form", { class: "form-grid", onsubmit: async (e) => {
    e.preventDefault();
    const values = formValues(e.target);
    const body = build ? build(values) : values;
    if (!build) {
      for (const [k, v] of Object.entries(body)) if (/id|amount|total|value|version/.test(k) && v !== "") body[k] = Number(v);
    }
    try { await api(createPath, { method: "POST", body: JSON.stringify(body) }); e.target.reset(); status("Created.", "success"); reload(); }
    catch (error) { showError(error); }
  } }, [...fields, el("div", { class: "row" }, [el("button", { class: "button primary", type: "submit", text: "Create" })])]);
}

const input = (name, label, required = false, type = "text", extra = {}) => el("label", {}, [label, el("input", { name, type, required: required || undefined, ...extra })]);
const area = (name, label) => el("label", {}, [label, el("textarea", { name })]);
const select = (name, label, options) => el("label", {}, [label, el("select", { name }, options.map((o) => el("option", { value: o, text: o })))]);

function meetingCreate(reload) {
  return form("/api/meetings", [
    input("prospect_id", "Prospect ID", true, "number"),
    input("title", "Title", true),
    // The API rejects naive datetimes; require an explicit offset.
    input("scheduled_at", "Scheduled at (ISO with offset)", true, "text", { placeholder: "2026-01-31T10:00:00+05:30" }),
    input("timezone", "Timezone", false, "text", { placeholder: "UTC" }),
    area("agenda", "Agenda"),
  ], reload);
}

function requirementCreate(reload) {
  return form("/api/client-requirements", [
    input("prospect_id", "Prospect ID", true, "number"),
    input("document_version", "Document version", true, "number", { value: "1", min: "1" }),
    area("summary", "Business problem summary"),
    select("hosting_mode", "Hosting mode", ["UNDECIDED", "CLIENT_HOSTED", "CLIENT_LOCAL", "MEDIA_HOUSE_MANAGED", "HYBRID"]),
    input("retention", "Retention"),
    input("export_and_deletion", "Export and deletion"),
  ], reload, (values) => ({
    prospect_id: Number(values.prospect_id),
    document_version: Number(values.document_version || 1),
    business_problem: { summary: values.summary || "" },
    scope: {},
    data_handling: {
      hosting_mode: values.hosting_mode || "UNDECIDED",
      data_categories: [],
      external_processors: [],
      retention: values.retention || "",
      export_and_deletion: values.export_and_deletion || "",
    },
  }));
}

function proposalCreate(reload) {
  return form("/api/proposals", [
    input("prospect_id", "Prospect ID", true, "number"),
    input("title", "Title", true),
    area("body", "Body"),
  ], reload, (values) => {
    const body = { prospect_id: Number(values.prospect_id), title: values.title };
    if (values.body) body.body = { summary: values.body };
    return body;
  });
}

function invoiceCreate(reload) {
  return form("/api/invoices", [
    input("proposal_id", "Proposal ID", true, "number"),
    input("amount", "Amount (minor units)", true, "number"),
    input("currency", "Currency", false, "text", { value: "INR" }),
    input("status", "Status", false, "text", { value: "PENDING" }),
  ], reload);
}

function supportCreate(reload) {
  return form("/api/support-tickets", [
    input("subject", "Subject", true),
    area("body", "Body"),
    select("priority", "Priority", ["low", "medium", "high", "urgent"]),
    input("channel", "Channel", true, "text", { placeholder: "email, phone, portal..." }),
  ], reload);
}

function renewalCreate(reload) {
  return form("/api/renewals", [
    input("proposal_id", "Proposal ID", true, "number"),
    input("invoice_id", "Invoice ID", true, "number"),
    input("expected_value", "Expected value", true, "number"),
    input("currency", "Currency", true),
    input("renewal_due", "Renewal due", true),
    input("support_scope", "Support scope"),
  ], reload);
}
