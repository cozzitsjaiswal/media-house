import { api, actionButton, badge, clear, confirmAction, el, empty, notify, panel, showError, skeleton, table } from "../common.js";

export function renderOutreach(panel_) {
  clear(panel_).appendChild(skeleton(5));
  load(panel_);
}

async function load(panel_) {
  clear(panel_).appendChild(skeleton(5));
  try {
    const drafts = await api("/api/outreach-drafts");
    clear(panel_);
    panel_.appendChild(panel("Outreach queue", [
      drafts.length
        ? table(["ID", "Prospect", "Channel", "Status", "Subject", "Approved", "Actions"], drafts, (name, row) => cell(name, row, panel_))
        : empty("Approve a prospect to generate a draft.", "No outreach drafts"),
    ], [actionButton("Refresh", () => load(panel_), "button ghost")], "Approve, then dispatch"));
  } catch (error) { clear(panel_); showError(error); }
}

function cell(name, row, panel_) {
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
  if (approved) {
    return actionButton("Dispatch", async () => {
      const ok = await confirmAction({
        title: "Dispatch this draft?",
        message: "The draft will be sent through the configured outreach channel.",
        detail: `Draft #${row.id} · prospect ${row.prospect_id}`,
        confirmLabel: "Dispatch",
      });
      if (!ok) return;
      try {
        await api(`/api/outreach-drafts/${row.id}/dispatch`, { method: "POST" });
        notify("Dispatch requested.", "success", "Outreach"); load(panel_);
      } catch (error) { showError(error); }
    }, "button small primary");
  }
  return actionButton("Approve", async () => {
    try {
      await api(`/api/outreach-drafts/${row.id}/approve`, { method: "POST" });
      notify("Draft approved.", "success", "Outreach"); load(panel_);
    } catch (error) { showError(error); }
  });
}
