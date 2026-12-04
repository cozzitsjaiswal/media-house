import { api, apiText, clearSession, clear, el, describeError, status, onUnauthorized, setToken, token, formValues, refreshSession, downloadText } from "./common.js";

export async function setupSession({ surface, onSignedIn }) {
  const workspace = document.getElementById("workspace");
  const loginScreen = document.getElementById("login-screen");
  const changeScreen = document.getElementById("change-screen");
  const logout = document.getElementById("logout-button");
  const changeLink = document.getElementById("show-change");
  const name = document.getElementById("session-name");
  const welcome = document.getElementById("welcome-line");
  const inviteScreen = document.getElementById("invite-screen");
  const resetScreen = document.getElementById("reset-screen");

  function showOnly(screen) {
    [loginScreen, inviteScreen, resetScreen, changeScreen].forEach((node) => {
      if (node) node.hidden = node !== screen;
    });
    if (!screen) {
      workspace.hidden = false;
      logout.hidden = false;
    } else {
      workspace.hidden = true;
      logout.hidden = true;
    }
    // Changing a password needs the caller's bearer token, so the entry point
    // only exists while signed in.
    if (changeLink) changeLink.hidden = Boolean(screen);
  }

  async function activate(user) {
    name.textContent = `${user.name || user.email} · ${user.role}`;
    welcome.textContent = `Signed in as ${user.email} (${user.role})`;
    showOnly(null);
    await onSignedIn(user);
  }

  onUnauthorized(() => {
    name.textContent = "Signed out";
    workspace.hidden = true;
    logout.hidden = true;
    showOnly(loginScreen);
    status("Session expired or revoked. Please sign in again.", "error");
  });

  logout.addEventListener("click", async () => {
    try { await api("/api/auth/revoke", { method: "DELETE" }); }
    catch { /* local session is cleared even if the server refuses */ }
    clearSession();
    name.textContent = "Signed out";
    workspace.hidden = true;
    logout.hidden = true;
    showOnly(loginScreen);
    status("Signed out.", "success");
  });

  document.getElementById("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    status("Signing in…");
    try {
      const body = formValues(event.target);
      if (surface === "operator" && !/^(operator|admin)$/i.test(body.email || "")) {
        // Email role is not inferred here; the API enforces permissions.
      }
      const result = await api("/api/auth/login", { method: "POST", body: JSON.stringify(body) });
      setToken(result.token);
      await activate(result.user);
      status("Signed in.", "success");
    } catch (error) { status(describeError(error), "error"); }
  });

  document.getElementById("change-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api("/api/auth/password-change", { method: "POST", body: JSON.stringify(formValues(event.target)) });
      event.target.reset();
      showOnly(null);
      status("Password changed. Other sessions were signed out.", "success");
    } catch (error) { status(describeError(error), "error"); }
  });

  document.querySelectorAll(".back-to-login").forEach((button) => {
    // Signed-in flows (password change) return to the workspace.
    button.addEventListener("click", () => showOnly(token() ? null : loginScreen));
  });
  changeLink?.addEventListener("click", () => showOnly(changeScreen));

  if (surface === "operator") {
    const invite = document.getElementById("invite-form");
    const reset = document.getElementById("reset-form");
    document.getElementById("show-invite").addEventListener("click", () => showOnly(inviteScreen));
    document.getElementById("show-reset").addEventListener("click", () => showOnly(resetScreen));
    invite.addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        const result = await api("/api/auth/invitations/accept", { method: "POST", body: JSON.stringify(formValues(event.target)) });
        setToken(result.token || "");
        event.target.reset();
        showOnly(loginScreen);
        status("Invitation accepted. Sign in with your new password.", "success");
      } catch (error) { status(describeError(error), "error"); }
    });
    reset.addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await api("/api/auth/password-resets/accept", { method: "POST", body: JSON.stringify(formValues(event.target)) });
        event.target.reset();
        showOnly(loginScreen);
        status("Password reset. Sign in with your new password.", "success");
      } catch (error) { status(describeError(error), "error"); }
    });
  }

  if (token()) {
    try { await activate(await refreshSession()); }
    catch { clearSession(); showOnly(loginScreen); }
  } else showOnly(loginScreen);
}

export function setupTabs(definitions) {
  const tabs = document.getElementById("tabs");
  const panels = document.getElementById("tab-panels");
  const built = [];
  clear(tabs); clear(panels);
  definitions.forEach((definition, index) => {
    const panel = el("div", { id: `panel-${index}`, class: "tab-panel", role: "tabpanel" });
    const button = el("button", {
      type: "button", class: "tab", role: "tab", text: definition.title,
      "aria-controls": panel.id, "aria-selected": index === 0 ? "true" : "false",
    });
    panel.hidden = index !== 0;
    button.addEventListener("click", () => {
      built.forEach((item) => { item.button.setAttribute("aria-selected", "false"); item.panel.hidden = true; });
      button.setAttribute("aria-selected", "true");
      panel.hidden = false;
      definition.load?.(panel);
    });
    tabs.appendChild(button); panels.appendChild(panel);
    built.push({ button, panel });
    if (definition.render) definition.render(panel);
  });
  if (definitions[0]?.load) definitions[0].load(built[0].panel);
}

export async function auditCsv() {
  const { text, filename } = await apiText("/api/auth/audit?format=csv&limit=500");
  downloadText(text, filename);
}
