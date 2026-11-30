import { api, onUnauthorized, setCsrf } from "./api.js";
import { errorBox } from "./components.js";
import { $, html, on, parseHash, setHTML } from "./dom.js";
import { icon } from "./icons.js";
import { applyTheme, currentTheme } from "./theme.js";
import { dashboardView } from "./views/dashboard.js";
import { jobsView } from "./views/jobs.js";
import { libraryView } from "./views/library.js";
import { renderLogin } from "./views/login.js";
import { settingsView } from "./views/settings.js";
import { translateView } from "./views/translate.js";

const ROUTES = {
  dashboard: ["Dashboard", "dashboard", dashboardView],
  library: ["Library", "library", libraryView],
  translate: ["Translate", "translate", translateView],
  jobs: ["Jobs", "jobs", jobsView],
  settings: ["Settings", "settings", settingsView],
};

let session = null;
let cleanup = null;
let navToken = 0;
let settingsCache = null;
let shellTimer = null;

const ctx = {
  async settings(force = false) {
    if (!settingsCache || force) settingsCache = await api.get("/api/settings");
    return settingsCache;
  },
  invalidateSettings() {
    settingsCache = null;
  },
  updateShell(status) {
    renderStoragePill(status.storage);
    renderJobCount(status.jobs.active.filter((j) => j.status === "running" || j.status === "pending").length);
  },
};

function renderStoragePill(storage) {
  const pill = $("#storage-pill");
  if (!pill) return;
  pill.className = `status-pill ${storage.ok ? "ok" : "bad"}`;
  pill.title = storage.message;
  setHTML(pill, html`${icon("disk", { size: 14 })}<span>NAS ${storage.ok ? "mounted" : "unavailable"}</span>`);
}

function renderJobCount(count) {
  const counter = $("#job-count");
  if (!counter) return;
  counter.hidden = !count;
  counter.textContent = String(count);
}

async function pollShell() {
  clearTimeout(shellTimer);
  if (!session) return;
  try {
    const [storage, jobs] = await Promise.all([
      api.get("/api/storage"),
      api.get("/api/jobs", { status: ["running", "pending"], page_size: 5 }),
    ]);
    renderStoragePill(storage);
    renderJobCount(jobs.total);
  } catch {
    // Connectivity problems surface in the views; the shell just retries.
  }
  shellTimer = setTimeout(pollShell, 20000);
}

function themeIcon() {
  const theme = currentTheme();
  return icon(theme === "dark" ? "moon" : theme === "light" ? "sun" : "monitor");
}

function showLogin(authConfigured = true) {
  clearTimeout(shellTimer);
  if (cleanup) cleanup();
  cleanup = null;
  session = null;
  setCsrf(null);
  renderLogin($("#app"), {
    authConfigured,
    onLogin(result) {
      session = result;
      setCsrf(result.csrf_token);
      showShell();
    },
  });
}

function showShell() {
  setHTML($("#app"), html`<div class="shell">
    <aside class="sidebar" aria-label="Primary">
      <div class="sidebar-top">
        <a class="brand" href="#/dashboard">${icon("translate", { size: 22 })}<span>Subtitle Translator</span></a>
        <button class="btn btn-ghost btn-icon nav-toggle" data-nav-toggle aria-expanded="false" aria-controls="nav"
          aria-label="Toggle navigation">${icon("menu")}</button>
      </div>
      <nav id="nav" class="nav">${Object.entries(ROUTES).map(([key, [label, ic]]) => html`<a href="#/${key}"
        class="nav-link" data-route="${key}">${icon(ic)}<span>${label}</span>
        ${key === "jobs" ? html`<span class="count" id="job-count" hidden></span>` : ""}</a>`)}</nav>
      <div class="sidebar-footer">
        <span id="storage-pill" class="status-pill">${icon("disk", { size: 14 })}<span>NAS …</span></span>
        <div class="sidebar-actions">
          <button class="btn btn-ghost btn-icon" data-theme-toggle aria-label="Change theme" title="Theme">${themeIcon()}</button>
          <button class="btn btn-ghost btn-icon" data-logout aria-label="Sign out" title="Sign out (${session.username})">${icon("logout")}</button>
        </div>
      </div>
    </aside>
    <main class="main" id="main" tabindex="-1"><div id="view" class="view"></div></main>
  </div>`);

  const app = $("#app");
  on(app, "click", "[data-theme-toggle]", (_ev, el) => {
    const order = ["system", "light", "dark"];
    applyTheme(order[(order.indexOf(currentTheme()) + 1) % order.length]);
    setHTML(el, themeIcon());
  });
  on(app, "click", "[data-logout]", async () => {
    try {
      await api.post("/api/logout");
    } finally {
      showLogin();
    }
  });
  on(app, "click", "[data-nav-toggle]", (_ev, el) => {
    const open = el.getAttribute("aria-expanded") !== "true";
    el.setAttribute("aria-expanded", open);
    $(".sidebar").classList.toggle("open", open);
  });
  on(app, "click", ".nav-link", () => {
    $(".sidebar").classList.remove("open");
    $("[data-nav-toggle]").setAttribute("aria-expanded", "false");
  });
  route();
}

async function route() {
  if (!session) return;
  const { parts, params } = parseHash();
  const key = ROUTES[parts[0]] ? parts[0] : "dashboard";
  const [label, , view] = ROUTES[key];
  const token = ++navToken;
  pollShell();
  for (const link of document.querySelectorAll(".nav-link")) {
    if (link.dataset.route === key) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (cleanup) cleanup();
  cleanup = null;
  // Each navigation renders into its own container: a slower, superseded view
  // can only write into a detached node, never over the current page.
  const root = document.createElement("div");
  root.className = "view-root";
  $("#view").replaceChildren(root);
  setHTML(root, html`<div class="loading">Loading…</div>`);
  document.title = `${label} · Subtitle Translator`;
  try {
    const result = await view(root, params, ctx, parts);
    if (token !== navToken) {
      if (result) result();
      return;
    }
    cleanup = result || null;
  } catch (error) {
    if (token !== navToken || error.status === 401) return;
    setHTML(root, errorBox(error.message));
  }
  $("#main")?.focus({ preventScroll: true });
}

async function boot() {
  applyTheme();
  onUnauthorized(() => {
    if (session) showLogin();
  });
  window.addEventListener("hashchange", route);
  try {
    const current = await api.get("/api/session");
    if (current.authenticated) {
      session = current;
      setCsrf(current.csrf_token);
      showShell();
    } else {
      showLogin(current.auth_configured);
    }
  } catch (error) {
    setHTML($("#app"), html`<main class="login-screen">${errorBox(error.message)}</main>`);
  }
}

boot();
