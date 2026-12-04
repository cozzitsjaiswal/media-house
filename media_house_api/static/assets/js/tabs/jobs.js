import { api, actionButton, applyPage, badge, clear, el, empty, loading, pager, showError, status, table, withCursor } from "../common.js";

export function renderJobs(panel) {
  clear(panel);
  const state = { cursor: null, nextCursor: null, hasMore: false, limit: 25, history: [null], items: [] };
  const listTarget = el("div");
  const page = pager(state, load);
  panel.appendChild(el("section", { class: "panel" }, [
    el("div", { class: "section-head" }, [el("h2", { text: "Autonomous jobs" }), actionButton("Refresh", load, "button ghost")]),
    listTarget, page,
  ]));
  load();

  async function load() {
    clear(listTarget).appendChild(loading());
    try {
      const data = await api(withCursor("/api/jobs", state, { paginated: "true" }));
      applyPage(state, data);
      clear(listTarget);
      listTarget.appendChild(state.items.length
        ? table(["ID", "Type", "Status", "Attempts", "Last error", "Actions"], state.items, (name, row) => cell(name, row, load))
        : empty("No jobs queued."));
      page.replaceWith(pager(state, load));
    } catch (error) { clear(listTarget); showError(error); }
  }
}

function cell(name, row, reload) {
  if (name === "ID") return row.id;
  if (name === "Type") return row.job_type || row.type || "—";
  if (name === "Status") return badge(row.status);
  if (name === "Attempts") return `${row.attempts ?? 0}/${row.max_attempts ?? "—"}`;
  if (name === "Last error") return row.last_error ? String(row.last_error).slice(0, 120) : "—";
  return el("div", { class: "row" }, [
    actionButton("Retry", async () => {
      try { await api(`/api/jobs/${row.id}/retry`, { method: "POST" }); status("Job retried.", "success"); reload(); }
      catch (error) { showError(error); }
    }),
    actionButton("Cancel", async () => {
      try { await api(`/api/jobs/${row.id}/cancel`, { method: "POST" }); status("Job cancelled.", "success"); reload(); }
      catch (error) { showError(error); }
    }, "button small danger"),
  ]);
}
