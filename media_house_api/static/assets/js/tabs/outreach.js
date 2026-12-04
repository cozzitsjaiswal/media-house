import { api, actionButton, badge, clear, el, empty, loading, showError, status, table } from "../common.js";

export function renderOutreach(panel) {
  clear(panel).appendChild(loading());
  load(panel);
}

async function load(panel) {
  clear(panel).appendChild(loading());
  try {
    const drafts = await api("/api/outreach-drafts");
    clear(panel);
    panel.appendChild(el("section", { class: "panel" }, [
      el("div", { class: "section-head" }, [el("h2", { text: "Outreach queue" }), actionButton("Refresh", () => load(panel), "button ghost")]),
      drafts.length ? table(["ID", "Prospect", "Channel", "Status", "Subject", "Approved", "Actions"], drafts, (name, row) => cell(name, row, panel))
        : empty("No outreach drafts."),
    ]));
  } catch (error) { clear(panel); showError(error); }
}

function cell(name, row, panel) {
  if (name === "ID") return row.id;
  if (name === "Prospect") return row.prospect_id;
  if (name === "Channel") return row.channel || "—";
  if (name === "Status") return badge(row.status);
  if (name === "Subject") return row.subject;
  // The draft row keeps status=PENDING_APPROVAL; the approval is recorded in
  // approved_by/approved_at, so surface those rather than implying no approval.
  if (name === "Approved") return row.approved_at ? `${row.approved_by || "operator"} · ${row.approved_at}` : "—";
  // Approval is one-way and dispatch requires it, so each row offers only the
  // action that is currently valid.
  const approved = Boolean(row.approved_at);
  return el("div", { class: "row" }, approved ? [
    actionButton("Dispatch", async () => {
      try { await api(`/api/outreach-drafts/${row.id}/dispatch`, { method: "POST" }); status("Dispatch requested.", "success"); load(panel); }
      catch (error) { showError(error); }
    }),
  ] : [
    actionButton("Approve", async () => {
      try { await api(`/api/outreach-drafts/${row.id}/approve`, { method: "POST" }); status("Draft approved.", "success"); load(panel); }
      catch (error) { showError(error); }
    }),
  ]);
}
