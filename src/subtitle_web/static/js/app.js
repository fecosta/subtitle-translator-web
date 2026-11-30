import { api, onUnauthorized, setCsrf } from "./api.js";
import { errorBox, initMenus, loadingState, menuButton, navigated } from "./components.js";
import { $, $all, html, on, parseHash, setHTML } from "./dom.js";
import { icon } from "./icons.js";
import { THEMES, applyTheme, currentTheme, setSidebarCollapsed, sidebarCollapsed } from "./theme.js";
import { dashboardView } from "./views/dashboard.js";
import { jobsView } from "./views/jobs.js";
import { libraryView } from "./views/library.js";
import { renderLogin } from "./views/login.js";
import { settingsView } from "./views/settings.js";
import { translateView } from "./views/translate.js";

const ROUTES = {
  dashboard: { label: "Dashboard", icon: "dashboard", view: dashboardView },
  library: { label: "Library", icon: "library", view: libraryView },
  translate: { label: "Translate", icon: "translate", view: translateView },
  jobs: { label: "Jobs", icon: "jobs", view: jobsView },
  settings: { label: "Settings", icon: "settings", view: settingsView },
};
const NAV = [
  ["Workspace", ["dashboard", "library", "translate", "jobs"]],
  ["Management", ["settings"]],
];

let session = null;
let cleanup = null;
let navToken = 0;
let settingsCache = null;
let shellTimer = null;
let shellOffs = [];

const ctx = {
  async settings(force = false) {
    if (!settingsCache || force) settingsCache = await api.get("/api/settings");
    return settingsCache;
  },
  invalidateSettings() {
    settingsCache = null;
  },
  updateShell(status) {
    renderStorage(status.storage);
    renderJobCount(status.jobs.active.filter((j) => j.status === "running" || j.status === "pending").length);
  },
  /** Breadcrumbs after "Home": [{label, href?}], the last one is the current page. */
  setCrumbs(items) {
    renderCrumbs(items);
  },
};

function renderCrumbs(items) {
  const list = $("#crumbs");
  if (!list) return;
  const all = items.length ? [{ label: "Home", href: "#/dashboard" }, ...items] : [{ label: "Dashboard" }];
  setHTML(list, all.map((c, i) => (i === all.length - 1
    ? html`<li><span aria-current="page">${c.label}</span></li>`
    : html`<li><a href="${c.href}">${c.label}</a></li>`)));
}

function renderStorage(storage) {
  const pill = $("#storage-pill");
  if (!pill) return;
  const text = `NAS ${storage.ok ? "mounted" : "unavailable"}`;
  pill.dataset.tip = text;
  pill.title = storage.message || text;
  setHTML(pill, html`<span class="status-dot ${storage.ok ? "ok" : "bad"}" aria-hidden="true"></span>
    <span class="sys-text">${text}</span>`);
}

function renderJobCount(count) {
  const counter = $("#job-count");
  if (counter) {
    counter.hidden = !count;
    counter.textContent = String(count);
    counter.setAttribute("aria-label", `${count} active`);
  }
  const chip = $("#activity-chip");
  if (chip) {
    chip.hidden = !count;
    setHTML(chip, html`${icon("spinner", { size: 14 })}<span>${count} ${count === 1 ? "job" : "jobs"} running</span>`);
  }
}

async function pollShell() {
  clearTimeout(shellTimer);
  if (!session) return;
  try {
    const [storage, jobs] = await Promise.all([
      api.get("/api/storage"),
      api.get("/api/jobs", { status: ["running", "pending"], page_size: 5 }),
    ]);
    renderStorage(storage);
    renderJobCount(jobs.total);
  } catch {
    // Connectivity problems surface in the views; the shell just retries.
  }
  shellTimer = setTimeout(pollShell, 20000);
}

function themeMenu() {
  const theme = currentTheme();
  const meta = THEMES.find(([key]) => key === theme);
  return menuButton({
    label: `Theme: ${meta[2]}`,
    iconName: meta[1],
    attrsMap: { "data-theme-menu": "" },
    items: [{ heading: "Appearance" }, ...THEMES.map(([key, ic, label]) => ({
      label, icon: ic, checked: key === theme, attrs: { "data-theme-choice": key },
    }))],
  });
}

function showLogin(authConfigured = true) {
  clearTimeout(shellTimer);
  navigated();
  for (const dialog of $all("dialog[open]")) dialog.close();
  if (cleanup) cleanup();
  cleanup = null;
  shellOffs.forEach((off) => off());
  shellOffs = [];
  session = null;
  setCsrf(null);
  document.title = "Sign in · Subtitle Translator";
  renderLogin($("#app"), {
    authConfigured,
    onLogin(result) {
      session = result;
      setCsrf(result.csrf_token);
      showShell();
    },
  });
}

function navLink(key) {
  const route = ROUTES[key];
  return html`<li><a href="#/${key}" class="nav-link" data-route="${key}" data-tip="${route.label}" data-tip-pos="right">
    ${icon(route.icon)}<span class="nav-label">${route.label}</span>
    ${key === "jobs" ? html`<span class="nav-count" id="job-count" hidden></span>` : ""}</a></li>`;
}

function setDrawer(open) {
  const shell = $(".shell");
  if (!shell) return;
  const wasOpen = shell.classList.contains("nav-open");
  shell.classList.toggle("nav-open", open);
  $("[data-nav-open]")?.setAttribute("aria-expanded", String(open));
  const mainCol = $(".main-col");
  if (mainCol) mainCol.inert = open;
  if (open) $(".sidebar .nav-link")?.focus();
  else if (wasOpen) $("[data-nav-open]")?.focus();
}

function setCollapsed(collapsed) {
  $(".shell")?.classList.toggle("is-collapsed", collapsed);
  for (const button of $all("[data-sidebar-toggle]")) button.setAttribute("aria-expanded", String(!collapsed));
  setSidebarCollapsed(collapsed);
}

function showShell() {
  const initial = (session.username || "?").slice(0, 1);
  setHTML($("#app"), html`<div class="shell ${sidebarCollapsed() ? "is-collapsed" : ""}">
    <aside class="sidebar" id="sidebar" aria-label="Sidebar">
      <div class="sidebar-head">
        <a class="brand" href="#/dashboard" data-tip="Subtitle Translator" data-tip-pos="right">
          <span class="brand-mark">${icon("translate", { size: 18 })}</span>
          <span class="brand-text"><span class="brand-name">Subtitle Translator</span><span class="brand-sub">Subtitle management</span></span></a>
        <button type="button" class="btn btn-ghost btn-icon btn-sm sidebar-collapse" data-sidebar-toggle aria-controls="sidebar"
          aria-expanded="true" aria-label="Collapse sidebar" title="Collapse sidebar">${icon("sidebar", { size: 16 })}</button>
        <button type="button" class="btn btn-ghost btn-icon btn-sm sidebar-close" data-nav-close aria-label="Close navigation">${icon("x", { size: 16 })}</button>
      </div>
      <nav id="nav" class="nav" aria-label="Primary">${NAV.map(([title, keys]) => html`<div class="nav-group">
        <h2 class="nav-heading">${title}</h2><ul class="nav-list">${keys.map(navLink)}</ul></div>`)}</nav>
      <div class="sidebar-foot">
        <button type="button" class="btn btn-ghost btn-icon btn-sm sidebar-expand" data-sidebar-toggle aria-controls="sidebar"
          aria-expanded="false" aria-label="Expand sidebar" data-tip="Expand sidebar" data-tip-pos="right">${icon("sidebar", { size: 16 })}</button>
        <a id="storage-pill" class="sys-status" href="#/settings?tab=storage" data-tip="NAS status" data-tip-pos="right">
          <span class="status-dot" aria-hidden="true"></span><span class="sys-text">NAS …</span></a>
        <div class="user-row">
          <span class="avatar" aria-hidden="true">${initial}</span>
          <span class="user-name" title="Signed in as ${session.username}">${session.username}</span>
          <span data-theme-slot>${themeMenu()}</span>
          <button type="button" class="btn btn-ghost btn-icon btn-sm" data-logout aria-label="Sign out" title="Sign out (${session.username})">${icon("logout", { size: 16 })}</button>
        </div>
      </div>
    </aside>
    <div class="scrim" data-nav-close></div>
    <div class="main-col">
      <header class="topbar">
        <button type="button" class="btn btn-ghost btn-icon menu-btn" data-nav-open aria-controls="sidebar" aria-expanded="false"
          aria-label="Open navigation">${icon("menu")}</button>
        <nav class="crumbs" aria-label="Breadcrumb"><ol id="crumbs"></ol></nav>
        <div class="topbar-side"><a id="activity-chip" class="activity-chip" href="#/jobs?filter=active" hidden></a></div>
      </header>
      <main class="main" id="main" tabindex="-1"><div id="view" class="view"></div></main>
    </div>
  </div>`);
  setCollapsed(sidebarCollapsed());

  const app = $("#app");
  shellOffs.forEach((off) => off());
  const onKey = (ev) => {
    if (ev.key === "Escape" && $(".shell.nav-open") && !document.querySelector("dialog[open]")) setDrawer(false);
  };
  document.addEventListener("keydown", onKey);
  // Widening past the drawer breakpoint hides the drawer's controls: close it.
  const wide = window.matchMedia("(min-width: 901px)");
  const onWide = (ev) => {
    if (ev.matches && $(".shell.nav-open")) setDrawer(false);
  };
  wide.addEventListener("change", onWide);
  shellOffs = [
    () => document.removeEventListener("keydown", onKey),
    () => wide.removeEventListener("change", onWide),
    on(app, "click", "[data-theme-choice]", (_ev, el) => {
      const hadFocus = el === document.activeElement;
      applyTheme(el.dataset.themeChoice);
      setHTML($("[data-theme-slot]"), themeMenu());
      // The re-render replaced the focused item: keep keyboard focus on the new trigger.
      if (hadFocus) $("[data-theme-slot] [data-menu-trigger]")?.focus();
    }),
    on(app, "click", "[data-logout]", async () => {
      try {
        await api.post("/api/logout");
      } finally {
        showLogin();
      }
    }),
    on(app, "click", "[data-sidebar-toggle]", () => {
      setCollapsed(!$(".shell").classList.contains("is-collapsed"));
      $all("[data-sidebar-toggle]").find((b) => b.offsetParent !== null)?.focus();
    }),
    on(app, "click", "[data-nav-open]", () => setDrawer(true)),
    on(app, "click", "[data-nav-close]", () => setDrawer(false)),
    on(app, "click", ".nav-link, .brand, #storage-pill", () => {
      if ($(".shell.nav-open")) setDrawer(false);
    }),
  ];
  route();
}

async function route() {
  if (!session) return;
  const { parts, params } = parseHash();
  const key = ROUTES[parts[0]] ? parts[0] : "dashboard";
  const { label, view } = ROUTES[key];
  const token = ++navToken;
  pollShell();
  // Dialogs belong to the page that opened them, including ones still being prepared.
  navigated();
  for (const dialog of $all("dialog[open]")) dialog.close();
  for (const link of $all(".nav-link")) {
    if (link.dataset.route === key) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  renderCrumbs(key === "dashboard" ? [] : [{ label }]);
  if (cleanup) cleanup();
  cleanup = null;
  // Each navigation renders into its own container: a slower, superseded view
  // can only write into a detached node, never over the current page.
  const root = document.createElement("div");
  root.className = "view-root";
  $("#view").replaceChildren(root);
  setHTML(root, loadingState());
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
  initMenus();
  onUnauthorized(() => {
    if (session) showLogin();
  });
  window.addEventListener("hashchange", route);
  // The skip link moves focus without changing the route (a #main hash would).
  document.querySelector(".skip-link")?.addEventListener("click", (ev) => {
    const main = document.getElementById("main");
    if (!main) return;
    ev.preventDefault();
    main.focus();
  });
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
