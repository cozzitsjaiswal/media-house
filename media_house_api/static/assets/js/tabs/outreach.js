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
      drafts.length ? table(["ID", "Prospect", "Channel", "Status", "Subject", "Actions"], drafts, (name, row) => cell(name, row, panel))
        : empty("No outreach drafts."),
    ]));
  } catch (error) { clear(panel); showError(error); }
}

function cell(name, row, panel) {
  if (name === "ID") return row.id;
  if (name === "Prospect") return row.prospect_id;
  if (name === "Channel") return row.channel || "—";
  if (name === "Status") return badge(row.status);
  if (name === "Subject") return row.subject || row.content?.slice(0, 60) || "—";
  return el("div", { class: "row" }, [
    actionButton("Approve", async () => {
      try { await api(`/api/outreach-drafts/${row.id}/approve`, { method: "POST" }); status("Draft approved.", "success"); load(panel); }
      catch (error) { showError(error); }
    }),
    actionButton("Dispatch", async () => {
      try { await api(`/api/outreach-drafts/${row.id}/dispatch`, { method: "POST" }); status("Dispatch requested.", "success"); load(panel); }
      catch (error) { showError(error); }
    }),
  ]);
}
