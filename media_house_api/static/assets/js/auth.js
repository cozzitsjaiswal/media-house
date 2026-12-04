import { api, apiText, clearSession, clear, el, describeError, status, onUnauthorized, setToken, token, formValues, refreshSession, downloadText } from "./common.js";

function initials(user) {
  const source = String(user.name || user.email || "MH").trim();
  const parts = source.split(/[\s@._-]+/).filter(Boolean);
  const letters = parts.length > 1 ? parts[0][0] + parts[1][0] : source.slice(0, 2);
  return letters.toUpperCase();
}

export async function setupSession({ surface, onSignedIn }) {
  const shell = document.getElementById("app-shell");
  const authArea = document.getElementById("auth-area");
  const workspace = document.getElementById("workspace");
  const loginScreen = document.getElementById("login-screen");
  const changeScreen = document.getElementById("change-screen");
  const logout = document.getElementById("logout-button");
  const changeLink = document.getElementById("show-change");
  const chip = document.getElementById("session-chip");
  const avatar = document.getElementById("session-avatar");
  const name = document.getElementById("session-name");
  const role = document.getElementById("session-role");
  const welcome = document.getElementById("welcome-line");
  const pageTitle = document.getElementById("page-title");
  const inviteScreen = document.getElementById("invite-screen");
  const resetScreen = document.getElementById("reset-screen");

  function showOnly(screen) {
    [loginScreen, inviteScreen, resetScreen, changeScreen].forEach((node) => {
      if (node) node.hidden = node !== screen;
    });
    const signedIn = !screen;
    if (authArea) authArea.hidden = signedIn;
    if (shell) shell.hidden = !signedIn;
    if (workspace) workspace.hidden = !signedIn;
    if (logout) logout.hidden = !signedIn;
    if (chip) chip.hidden = !signedIn;
    // Changing a password needs the caller's bearer token, so the entry point
    // only exists while signed in.
    if (changeLink) changeLink.hidden = !signedIn;
  }

  function signedOut() {
    if (name) name.textContent = "Signed out";
    if (role) role.textContent = "";
    if (chip) chip.hidden = true;
    showOnly(loginScreen);
  }

  async function activate(user) {
    if (name) name.textContent = user.name || user.email;
    if (role) role.textContent = user.role;
    if (avatar) avatar.textContent = initials(user);
    if (welcome) welcome.textContent = `Signed in as ${user.email} · ${user.role}`;
    if (pageTitle && surface === "portal") pageTitle.textContent = "Your account";
    showOnly(null);
    await onSignedIn(user);
  }

  onUnauthorized(() => {
    signedOut();
    status("Your session expired or was revoked. Sign in again to continue.", "error");
  });

  logout.addEventListener("click", async () => {
    try { await api("/api/auth/revoke", { method: "DELETE" }); }
    catch { /* local session is cleared even if the server refuses */ }
    clearSession();
    signedOut();
    status("You have been signed out.", "success");
  });

  document.getElementById("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.target.querySelector('button[type="submit"]');
    if (button && button.dataset.busy === "true") return;
    if (button) { button.dataset.busy = "true"; button.disabled = true; button.setAttribute("aria-busy", "true"); }
    status("Signing in…");
    try {
      const body = formValues(event.target);
      const result = await api("/api/auth/login", { method: "POST", body: JSON.stringify(body) });
      setToken(result.token);
      await activate(result.user);
      status("Signed in.", "success");
    } catch (error) {
      status(describeError(error), "error");
    } finally {
      if (button) { button.dataset.busy = ""; button.disabled = false; button.removeAttribute("aria-busy"); }
    }
  });

  document.getElementById("change-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.target.querySelector('button[type="submit"]');
    if (button && button.dataset.busy === "true") return;
    if (button) { button.dataset.busy = "true"; button.disabled = true; button.setAttribute("aria-busy", "true"); }
    try {
      await api("/api/auth/password-change", { method: "POST", body: JSON.stringify(formValues(event.target)) });
      event.target.reset();
      showOnly(null);
      status("Password changed. Your other sessions were signed out.", "success");
    } catch (error) {
      status(describeError(error), "error");
    } finally {
      if (button) { button.dataset.busy = ""; button.disabled = false; button.removeAttribute("aria-busy"); }
    }
  });

  document.querySelectorAll(".back-to-login").forEach((button) => {
    // Signed-in flows (password change) return to the workspace.
    button.addEventListener("click", () => showOnly(token() ? null : loginScreen));
  });
  changeLink?.addEventListener("click", () => { status(""); showOnly(changeScreen); });

  if (surface === "operator") {
    const invite = document.getElementById("invite-form");
    const reset = document.getElementById("reset-form");
    document.getElementById("show-invite").addEventListener("click", () => { status(""); showOnly(inviteScreen); });
    document.getElementById("show-reset").addEventListener("click", () => { status(""); showOnly(resetScreen); });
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

  // A reset link minted from the admin panel opens this surface directly so
  // the operator can hand over one clickable URL instead of a bare token.
  const resetToken = new URLSearchParams(window.location.search).get("reset");
  const resetTokenField = document.querySelector("#reset-form input[name=token]");
  if (resetToken && resetTokenField) {
    resetTokenField.value = resetToken;
    status("");
    showOnly(resetScreen);
    document.querySelector("#reset-form input[name=password]")?.focus();
    return;
  }

  if (token()) {
    try { await activate(await refreshSession()); }
    catch { clearSession(); signedOut(); }
  } else signedOut();
}

export function setupTabs(definitions, heading = "") {
  const tabs = document.getElementById("tabs");
  const panels = document.getElementById("tab-panels");
  const pageTitle = document.getElementById("page-title");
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
      // Status is no longer cleared by loading(), so clear it on navigation
      // instead of letting another tab's message linger here.
      status("");
      built.forEach((item) => { item.button.setAttribute("aria-selected", "false"); item.panel.hidden = true; });
      button.setAttribute("aria-selected", "true");
      panel.hidden = false;
      if (pageTitle) pageTitle.textContent = definition.title;
      document.title = `Media House · ${definition.title}`;
      definition.load?.(panel);
    });
    tabs.appendChild(button); panels.appendChild(panel);
    built.push({ button, panel });
    if (definition.render) definition.render(panel);
  });
  // Tabs are rebuilt on every sign-in, so reset the header too: otherwise a
  // title from the previous session lingers over the first panel. A caller
  // that wants a fixed heading (the client portal) passes one in.
  const initialTitle = heading || definitions[0]?.title;
  if (pageTitle && initialTitle) pageTitle.textContent = initialTitle;
  if (initialTitle) document.title = `Media House · ${initialTitle}`;
  if (definitions[0]?.load) definitions[0].load(built[0].panel);
}

export async function auditCsv() {
  const { text, filename } = await apiText("/api/auth/audit?format=csv&limit=500");
  downloadText(text, filename);
}
