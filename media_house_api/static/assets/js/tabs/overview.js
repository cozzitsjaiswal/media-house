import { api, badge, clear, el, empty, kpi, panel, showError, skeleton, table } from "../common.js";

export function renderOverview(panel_) {
  clear(panel_);
  const kpis = el("div", { class: "kpis" });
  // The header already owns #health-status; this panel keeps its own copy.
  const health = el("div", { class: "health", text: "Checking health…" });
  const pipelineTarget = el("div", {}, [skeleton(4)]);
  const revenueTarget = el("div", {}, [skeleton(3)]);

  panel_.append(
    kpis,
    panel("System health", [health]),
    panel("Pipeline stages", [pipelineTarget]),
    panel("Revenue", [revenueTarget]),
  );
  load();

  async function load() {
    try {
      const [pipeline, revenue, healthResult] = await Promise.all([
        api("/api/analytics/pipeline"), api("/api/analytics/revenue"), api("/api/health"),
      ]);
      clear(kpis);
      const cards = [
        { label: "Total prospects", value: pipeline.total_prospects, note: "All records", tone: "" },
        { label: "Active", value: pipeline.total_active, note: "In play right now", tone: "good" },
        { label: "Pipeline value", value: pipeline.total_value, note: "Weighted score", tone: "brand" },
        { label: "Revenue blocks", value: revenue.length, note: "Periods recorded", tone: "" },
      ];
      cards.forEach((card) => kpis.appendChild(kpi(card.label, card.value ?? 0, card.note, card.tone)));

      const ok = healthResult.status === "ok";
      health.textContent = `${ok ? "All systems operational" : healthResult.status} · ${healthResult.time}`;
      health.dataset.state = ok ? "ok" : "bad";
      const headerHealth = document.getElementById("health-status");
      if (headerHealth) {
        headerHealth.textContent = health.textContent;
        headerHealth.dataset.state = health.dataset.state;
      }

      clear(pipelineTarget);
      pipelineTarget.appendChild(pipeline.stages?.length
        ? table(["Stage", "Count", "Value"], pipeline.stages, (name, row) =>
          name === "Stage" ? badge(row.stage, "brand") : name === "Count" ? row.count : row.value_by_stage)
        : empty("No pipeline stages yet.", "Nothing in the pipeline"));

      clear(revenueTarget);
      revenueTarget.appendChild(revenue.length
        ? table(["Period", "Booked", "Recognized"], revenue, (name, row) => row[name.toLowerCase()])
        : empty("No revenue recorded yet.", "No revenue yet"));
    } catch (error) {
      clear(pipelineTarget);
      clear(revenueTarget);
      showError(error);
    }
  }
}
