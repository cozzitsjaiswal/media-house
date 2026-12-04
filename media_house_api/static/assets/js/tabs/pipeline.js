import { api, actionButton, badge, clear, confirmAction, el, empty, formValues, notify, panel, showError, skeleton, table } from "../common.js";

export function renderPipeline(panel_) {
  clear(panel_);
  const sections = [
    ["Meetings", "/api/meetings", ["id", "prospect_id", "title", "status", "scheduled_at"], meetingCreate, meetingActions],
    ["Client requirements", "/api/client-requirements", ["id", "prospect_id", "document_version", "status"], requirementCreate,
      (row, reload) => (row.status === "APPROVED" || row.status === "SUPERSEDED" ? "—" : actionButton("Approve", () => post(`/api/client-requirements/${row.id}/approve`, reload, "Requirement approved.")))],
    ["Proposals", "/api/proposals", ["id", "prospect_id", "title", "status"], proposalCreate,
      (row, reload) => (row.status === "APPROVED" ? "—" : actionButton("Approve", () => post(`/api/proposals/${row.id}/approve`, reload, "Proposal approved.")))],
    ["Invoices", "/api/invoices", ["id", "proposal_id", "amount", "currency", "status"], invoiceCreate,
      (row, reload) => row.status === "PENDING" ? el("div", { class: "row" }, [
        actionButton("Pay", () => post(`/api/invoices/${row.id}/pay`, reload, "Invoice marked paid.", {})),
        actionButton("Verify", () => post(`/api/invoices/${row.id}/verify`, reload, "Invoice verified.")),
      ]) : "—"],
    ["Support tickets", "/api/support-tickets", ["id", "subject", "priority", "status"], supportCreate, ticketActions],
    ["Renewals", "/api/renewals", ["id", "proposal_id", "invoice_id", "company_name", "expected_value", "currency", "status", "renewal_due"], renewalCreate],
  ];
  sections.forEach(([title, path, cols, create, action]) => panel_.appendChild(resourceSection(title, path, cols, create, action)));
}

function resourceSection(title, path, cols, createFn, actionFn) {
  const target = el("div", {}, [skeleton(3)]);
  const section = el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [
      el("h2", { text: title }),
      actionButton("Refresh", load, "button ghost"),
    ]),
    target,
    el("details", {}, [
      el("summary", { class: "link-button", text: `New ${title.toLowerCase().replace(/s$/, "")}` }),
      el("div", { class: "details-body" }, [createFn(load)]),
    ]),
  ]);
  async function load() {
    clear(target).appendChild(skeleton(3));
    try {
      const list = await api(path);
      clear(target);
      const headers = [...cols.map((c) => c.replace(/_/g, " ")), ...(actionFn ? ["actions"] : [])];
      target.appendChild(list.length
        ? table(headers, list, (name, row, index) => {
          if (actionFn && name === "actions") return actionFn(row, load);
          const key = cols[index];
          const value = row[key];
          if (name === "status") return badge(value);
          if (name === "priority") return badge(value, value === "urgent" || value === "high" ? "bad" : "warn");
          return value ?? "—";
        })
        : empty(`No ${title.toLowerCase()} yet.`));
    } catch (error) { clear(target); showError(error); }
  }
  load();
  return section;
}

async function post(path, reload, message, body) {
  const options = { method: "POST" };
  // Some POST endpoints require a JSON object body; send one when asked.
  if (body !== undefined) options.body = JSON.stringify(body);
  try { await api(path, options); notify(message, "success"); reload(); }
  catch (error) { showError(error); }
}

async function postConfirmed(path, reload, message, { title, detail }) {
  const ok = await confirmAction({
    title, message: "This action cannot be undone.", detail,
    confirmLabel: "Confirm", danger: true,
  });
  if (!ok) return;
  await post(path, reload, message);
}

function form(createPath, fields, reload, build, label = "Create") {
  return el("form", { class: "form-grid", onsubmit: async (e) => {
    const values = formValues(e.target);
    const body = build ? build(values) : values;
    if (!build) {
      for (const [k, v] of Object.entries(body)) if (/id|amount|total|value|version/.test(k) && v !== "") body[k] = Number(v);
    }
    try {
      await api(createPath, { method: "POST", body: JSON.stringify(body) });
      e.target.reset(); notify(`${label}d.`, "success");
      reload();
    } catch (error) { showError(error); }
  } }, [...fields, el("div", { class: "row span-2" }, [el("button", { class: "button primary", type: "submit", text: label })])]);
}

const input = (name, label, required = false, type = "text", extra = {}) => el("label", {}, [label, el("input", { name, type, required: required || undefined, ...extra })]);
const area = (name, label) => el("label", { class: "span-2" }, [label, el("textarea", { name })]);
const select = (name, label, options) => el("label", {}, [label, el("select", { name }, options.map((o) => el("option", { value: o, text: o })))]);

function meetingActions(row, reload) {
  const state = String(row.status || "").toLowerCase();
  if (state === "completed" || state === "cancelled" || state === "no_show") return "—";
  return el("div", { class: "row" }, [
    actionButton("Complete", () => post(`/api/meetings/${row.id}/complete`, reload, "Meeting completed.")),
    actionButton("No-show", () => post(`/api/meetings/${row.id}/no-show`, reload, "Meeting marked as a no-show.")),
    actionButton("Cancel", () => postConfirmed(`/api/meetings/${row.id}/cancel`, reload, "Meeting cancelled.", {
      title: "Cancel this meeting?", detail: `Meeting #${row.id} · ${row.title || ""}`,
    }), "button small danger"),
  ]);
}

function ticketActions(row, reload) {
  if (String(row.status || "").toLowerCase() === "closed") return "—";
  const status = el("select", {}, ["open", "pending", "resolved"].map((s) => el("option", { value: s, text: s, selected: s === String(row.status || "").toLowerCase() })));
  return el("div", { class: "row" }, [
    status,
    actionButton("Update", async () => {
      try {
        await api(`/api/support-tickets/${row.id}`, { method: "PATCH", body: JSON.stringify({ status: status.value }) });
        notify("Ticket updated.", "success", "Support"); reload();
      } catch (error) { showError(error); }
    }),
  ]);
}

function meetingCreate(reload) {
  return form("/api/meetings", [
    input("prospect_id", "Prospect ID", true, "number"),
    input("title", "Title", true),
    // The API rejects naive datetimes; require an explicit offset.
    input("scheduled_at", "Scheduled at (ISO with offset)", true, "text", { placeholder: "2026-01-31T10:00:00+05:30" }),
    input("timezone", "Timezone", false, "text", { placeholder: "UTC" }),
    area("agenda", "Agenda"),
  ], reload, null, "Schedule");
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
  ], reload, null, "Create ticket");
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
