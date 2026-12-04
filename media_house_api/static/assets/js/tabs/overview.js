import { api, clear, el, empty, loading, showError, status, table, badge } from "../common.js";

export function renderOverview(panel) {
  clear(panel);
  const kpis = el("div", { class: "kpis" });
  // The header already owns #health-status; this panel shows its own copy.
  const health = el("div", { class: "health", text: "Checking health…" });
  const healthBox = el("div", { class: "panel" }, [el("div", { class: "section-head" }, [el("h2", { text: "Live health" })]), health]);
  const pipelineBox = el("div", { class: "panel" }, [el("h2", { text: "Pipeline stages" }), loading()]);
  const revenueBox = el("div", { class: "panel" }, [el("h2", { text: "Revenue" }), loading()]);
  panel.append(kpis, healthBox, pipelineBox, revenueBox);
  load();

  async function load() {
    status("Loading overview…");
    try {
      const [pipeline, revenue, healthResult] = await Promise.all([
        api("/api/analytics/pipeline"), api("/api/analytics/revenue"), api("/api/health"),
      ]);
      clear(kpis);
      [["Total prospects", pipeline.total_prospects], ["Active", pipeline.total_active],
        ["Pipeline score", pipeline.total_value], ["Revenue blocks", revenue.length]]
        .forEach(([label, value]) => kpis.appendChild(el("div", { class: "kpi" }, [el("strong", { text: String(value ?? 0) }), el("span", { text: label })])));
      clear(health);
      health.textContent = `${healthResult.status} · ${healthResult.time}`;
      health.dataset.state = healthResult.status === "ok" ? "ok" : "bad";
      const headerHealth = document.getElementById("health-status");
      if (headerHealth) {
        headerHealth.textContent = health.textContent;
        headerHealth.dataset.state = health.dataset.state;
      }
      clear(pipelineBox).appendChild(el("h2", { text: "Pipeline stages" }));
      pipelineBox.appendChild(pipeline.stages?.length
        ? table(["Stage", "Count", "Value"], pipeline.stages, (name, row) =>
          name === "Stage" ? badge(row.stage) : name === "Count" ? row.count : row.value_by_stage)
        : empty("No pipeline stages yet."));
      clear(revenueBox).appendChild(el("h2", { text: "Revenue" }));
      revenueBox.appendChild(revenue.length
        ? table(["Period", "Booked", "Recognized"], revenue, (name, row) => row[name.toLowerCase()])
        : empty("No revenue recorded yet."));
      status("Overview updated.", "success");
    } catch (error) { showError(error); }
  }
}
