import { setupSession, setupTabs } from "./auth.js";
import { renderOverview } from "./tabs/overview.js";
import { renderProspects } from "./tabs/prospects.js";
import { renderOutreach } from "./tabs/outreach.js";
import { renderPipeline } from "./tabs/pipeline.js";
import { renderJobs } from "./tabs/jobs.js";
import { renderAdmin } from "./tabs/admin.js";

setupSession({
  surface: "operator",
  onSignedIn: async (user) => {
    const definitions = [
      { title: "Overview", render: renderOverview },
      { title: "Prospects & Discovery", render: renderProspects },
      { title: "Outreach Queue", render: renderOutreach },
      { title: "Pipeline Ops", render: renderPipeline },
      { title: "Autonomous Jobs", render: renderJobs },
    ];
    // The admin tab needs the signed-in user so it can hide actions the API
    // refuses on your own account (self role/activation changes).
    if (user.role === "admin") definitions.push({ title: "Admin", render: (panel) => renderAdmin(panel, user) });
    setupTabs(definitions);
  },
});
