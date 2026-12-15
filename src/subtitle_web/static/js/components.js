import { api } from "./api.js";
import { $, $all, escapeHtml, fmtDate, fmtInt, fmtRelative, fmtUSD, html, on, percent, randomKey, raw, setHTML } from "./dom.js";
import { icon } from "./icons.js";

// ======================================================================= vocabularies
// Labels and tones for server classifications. The meaning of every code comes from
// the server (coverage, recommendations, job categories); the UI only names them.

export const CATEGORY = {
  HAS_PT_BR: { label: "PT-BR", tone: "success", hint: "Confirmed Brazilian Portuguese subtitle" },
  HAS_GENERIC_PT: { label: "Generic PT", tone: "teal", hint: "Portuguese subtitle without a Brazil tag" },
  HAS_EN_ONLY: { label: "English only", tone: "info", hint: "English subtitle, no Portuguese" },
  HAS_UNLABELED: { label: "Unlabeled", tone: "violet", hint: "Subtitle without a language tag" },
  HAS_SPECIALIZED_ONLY: { label: "Specialized only", tone: "warning", hint: "Only forced/SDH/HI/CC variants" },
  NO_EXTERNAL_SUBS: { label: "No external subs", tone: "muted", hint: "No external SRT associated" },
  AMBIGUOUS: { label: "Ambiguous", tone: "danger", hint: "Subtitles match more than one video" },
};
export const CATEGORY_ORDER = Object.keys(CATEGORY);

// Effective PT-BR coverage: external subtitles AND embedded tracks, per video.
export const COVERAGE = {
  PT_BR: { label: "PT-BR available", tone: "success", hint: "Standard Brazilian Portuguese subtitle for every video (external or embedded)" },
  PT_BR_PARTIAL: { label: "PT-BR partial", tone: "warning", hint: "Brazilian Portuguese embedded in only some of the videos" },
  PT_BR_SPECIALIZED: { label: "PT-BR SDH only", tone: "warning", hint: "Only SDH/HI/CC Brazilian Portuguese: decide whether it is enough" },
  GENERIC_PT: { label: "Generic PT", tone: "teal", hint: "Portuguese not confirmed as Brazilian: review before translating" },
  AMBIGUOUS: { label: "Needs review", tone: "danger", hint: "Conflicting language metadata or ambiguous association" },
  NEEDS_TRANSLATION: { label: "Needs translation", tone: "info", hint: "English source available and no Portuguese subtitle" },
  NEEDS_EXTRACTION: { label: "Extract English", tone: "violet", hint: "Only embedded English: extract it before translating" },
  NO_SOURCE: { label: "No source", tone: "muted", hint: "No Portuguese subtitle and no usable English source" },
  LANGUAGE_MISMATCH: { label: "Language mismatch", tone: "danger", hint: "A subtitle's text is not in the language its name claims: review it" },
  PROBE_FAILED: { label: "Probe failed", tone: "orange", hint: "Embedded subtitles could not be inspected" },
  NOT_INSPECTED: { label: "Not inspected", tone: "muted", hint: "Embedded subtitles not inspected yet (run Discover embedded)" },
};
export const COVERAGE_ORDER = Object.keys(COVERAGE);

export const NEXT_ACTION = {
  none: { label: "Nothing to do", tone: "muted" },
  extract_pt_br: { label: "Extract PT-BR (optional)", tone: "success" },
  extract_en: { label: "Extract English", tone: "violet" },
  translate: { label: "Translate", tone: "info" },
  review: { label: "Review", tone: "warning" },
  discover: { label: "Discover embedded", tone: "muted" },
  refresh: { label: "Refresh discovery", tone: "orange" },
};

export const JOB_STATUS = {
  pending: { label: "Pending", tone: "muted" },
  running: { label: "Running", tone: "info" },
  paused: { label: "Paused", tone: "warning" },
  completed: { label: "Completed", tone: "success" },
  partially_completed: { label: "Partially completed", tone: "warning" },
  failed: { label: "Failed", tone: "danger" },
  cancelled: { label: "Cancelled", tone: "muted" },
  interrupted: { label: "Interrupted", tone: "orange" },
};

export const ITEM_STATUS = {
  pending: "muted", running: "info", done: "success", skipped: "muted", failed: "danger",
  budget_exceeded: "warning", cancelled: "muted", interrupted: "orange",
};

export const JOB_TYPE = {
  library_scan: "Library scan",
  coverage_scan: "Coverage discovery",
  extract: "Extraction",
  translate: "Translation",
  batch_translate: "Batch translation",
  timing_adjust: "Timing adjustment",
  subtitle_restore: "Subtitle restore",
  subtitle_delete: "Subtitle deletion",
  provider_search: "OpenSubtitles search",
  provider_download: "OpenSubtitles download",
  sync_analyze: "Auto Sync analysis",
  sync_apply: "Auto Sync apply",
  sync_verify: "Advanced speech verification",
  verify_language: "Language verification",
};

// What a job can affect (from the server's job category).
export const JOB_CATEGORY = {
  read_only: { label: "Read-only", tone: "muted", icon: "eye", hint: "Reads the library or searches the provider; writes no media files and uses no allowance" },
  local_processing: { label: "Local processing", tone: "teal", icon: "server", hint: "Analyzes media on this server (CPU); writes only application storage, no media files, no OpenAI, no allowance" },
  local_write: { label: "Local files", tone: "info", icon: "file", hint: "Writes subtitle files on the NAS; no OpenAI requests, no provider allowance" },
  provider_quota: { label: "OpenSubtitles quota", tone: "violet", icon: "globe", hint: "Each download uses OpenSubtitles download allowance; no OpenAI requests" },
  openai_paid: { label: "Paid · OpenAI", tone: "warning", icon: "coin", hint: "Uses OpenAI API requests (estimated cost)" },
};

export function jobCategoryBadge(job) {
  const meta = JOB_CATEGORY[job.category] || (job.paid ? JOB_CATEGORY.openai_paid : JOB_CATEGORY.read_only);
  return badge(meta.label, meta.tone, meta.hint);
}

// Advisory recommended action (server: recommend.py). Never performs anything.
export const RECOMMENDATION = {
  none: { tone: "success", short: "Nothing to do", icon: "checkCircle" },
  use_embedded: { tone: "success", short: "Embedded PT-BR", icon: "checkCircle" },
  review: { tone: "warning", short: "Review", icon: "alert" },
  discover: { tone: "muted", short: "Discover embedded", icon: "search" },
  search_provider: { tone: "info", short: "Search OpenSubtitles", icon: "globe" },
  wait_search: { tone: "info", short: "Searching…", icon: "clock" },
  download: { tone: "violet", short: "Download subtitle", icon: "download" },
  choose_download: { tone: "violet", short: "Choose subtitle", icon: "download" },
  translate: { tone: "info", short: "Translate", icon: "translate" },
  extract_en: { tone: "violet", short: "Extract English", icon: "extract" },
  manual: { tone: "muted", short: "Manual", icon: "info" },
};

export const PROVIDER_STATE = {
  not_configured: "OpenSubtitles not configured",
  not_searched: "Not searched on OpenSubtitles",
  searching: "OpenSubtitles search in progress",
  search_failed: "OpenSubtitles search failed (not the same as no subtitles)",
  no_result: "No suitable OpenSubtitles result",
  ambiguous: "OpenSubtitles results need a manual choice",
  match: "Suitable OpenSubtitles result found",
  expired: "OpenSubtitles results expired; search again",
};

export function recommendationBadge(rec, { short = false } = {}) {
  if (!rec) return badge("—", "muted");
  const meta = RECOMMENDATION[rec.code] || { tone: "muted" };
  const provider = PROVIDER_STATE[rec.provider] ? ` · ${PROVIDER_STATE[rec.provider]}` : "";
  return badge(short && meta.short ? meta.short : rec.label, meta.tone, `${rec.label}: ${rec.detail}${provider}`);
}

/** Human description of an operation scope recorded by the server. */
export function scopeText(scope) {
  if (!scope) return "";
  const where = [scope.show, scope.season_label].filter(Boolean).join(" · ");
  const kinds = {
    selection: "Selected items", all_matching: "All items matching the filters", season: "Entire season",
    show: "Entire show", library: "Entire library",
  };
  const count = scope.count !== undefined && scope.count !== null ? ` (${fmtInt(scope.count)})` : "";
  return `${kinds[scope.kind] || "Scope"}${count}${where ? ` — ${where}` : ""}`;
}

// ======================================================================= primitives

/** "partially_completed" → "Partially completed" (server status codes as labels). */
export function humanize(code) {
  const text = String(code ?? "").replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function badge(text, tone = "muted", title = "", extra = "") {
  return html`<span class="badge badge-${tone}${extra ? ` ${extra}` : ""}" title="${title}">${text}</span>`;
}

/** Escaped attribute list from an object: {"data-x": 1, disabled: true}. */
export function attrs(map = {}) {
  return raw(Object.entries(map)
    .filter(([, v]) => v !== false && v !== null && v !== undefined)
    .map(([k, v]) => (v === true ? escapeHtml(k) : `${escapeHtml(k)}="${escapeHtml(v)}"`))
    .join(" "));
}

function modelPrice(model) {
  if (!model) return "";
  return model.pricing_known
    ? `$${model.input_per_million} in / $${model.output_per_million} out per 1M tokens`
    : "No local pricing for this model: cost cannot be estimated.";
}

export function modelOptions(models, selected) {
  return models.map((m) => html`<option value="${m.name}" data-price="${modelPrice(m)}"
    ${m.name === selected ? "selected" : ""}>${m.name}${m.pricing_known ? "" : " (pricing unknown)"}</option>`);
}

export function modelPriceHint(models, selected) {
  return html`<small class="muted" data-model-price>${modelPrice(models.find((m) => m.name === selected))}</small>`;
}

// One delegated listener keeps every model select's price hint in sync.
document.addEventListener("change", (ev) => {
  const select = ev.target;
  if (!(select instanceof HTMLSelectElement) || !select.hasAttribute("data-model-select")) return;
  const hint = select.parentElement.querySelector("[data-model-price]");
  if (hint) hint.textContent = select.selectedOptions[0]?.dataset.price || "";
});

export function categoryBadge(category) {
  const meta = CATEGORY[category] || { label: category, tone: "muted", hint: "" };
  return badge(meta.label, meta.tone, meta.hint);
}

export function coverageBadge(status, reason = "") {
  if (!status) return badge("Unknown", "muted", "Coverage not evaluated yet");
  const meta = COVERAGE[status] || { label: status, tone: "muted", hint: "" };
  return badge(meta.label, meta.tone, reason || meta.hint, "badge-dot");
}

export function actionBadge(action) {
  const meta = NEXT_ACTION[action] || { label: action || "—", tone: "muted" };
  return badge(meta.label, meta.tone);
}

export function trackVariantBadges(normalized) {
  if (!normalized) return "";
  const out = [];
  if (normalized.forced) out.push(badge("Forced", "warning", "Forced/foreign-parts track: not full coverage"));
  if (normalized.sdh) out.push(badge("SDH", "violet", "SDH/HI/CC accessibility track"));
  if (normalized.commentary) out.push(badge("Commentary", "muted", "Commentary track: not dialogue coverage"));
  if (normalized.conflict) out.push(badge("Conflict", "danger", normalized.conflict));
  return out;
}

export function statusBadge(status) {
  const meta = JOB_STATUS[status] || { label: status, tone: "muted" };
  return badge(meta.label, meta.tone, "", "badge-dot");
}

export function decisionBadge(status) {
  const tones = {
    TRANSLATE: "success", SKIP: "muted", AMBIGUOUS: "danger", ERROR: "danger",
    ELIGIBLE: "success", UNKNOWN: "muted", would_extract: "success", skipped: "muted",
  };
  const labels = {
    TRANSLATE: "Translate", SKIP: "Skip", AMBIGUOUS: "Ambiguous", ERROR: "Error",
    would_extract: "Would extract", skipped: "Skip", ELIGIBLE: "Eligible", UNKNOWN: "Not probed",
  };
  return badge(labels[status] || status, tones[status] || "muted");
}

export function progressBar(done, total, { label = "", indeterminate = false, tone = "" } = {}) {
  const pct = percent(done, total);
  return html`<div class="progress ${indeterminate ? "indeterminate" : ""} ${tone ? `tone-${tone}` : ""}" role="progressbar"
      aria-valuemin="0" aria-valuemax="100" aria-valuenow="${indeterminate ? "" : pct}"
      aria-label="${label || "Progress"}">
      <div class="progress-bar" data-pct="${indeterminate ? 35 : pct}"></div>
    </div>`;
}

/** Stacked distribution bar. Each segment keeps a text title; the legend is the text equivalent. */
export function coverageBar(categories, total, meta = CATEGORY, label = "Coverage distribution") {
  if (!total) return html`<div class="coverage-bar empty"><span>No items indexed</span></div>`;
  const parts = Object.keys(meta).filter((c) => categories[c]);
  const text = parts.map((c) => `${meta[c].label}: ${categories[c]}`).join(", ");
  return html`<div class="coverage-bar" role="img" aria-label="${label}: ${text}">
    ${parts.map((c) => html`<span
      class="seg tone-${meta[c].tone}" data-w="${((categories[c] / total) * 100).toFixed(2)}"
      title="${meta[c].label}: ${categories[c]}"></span>`)}
  </div>`;
}

export function coverageLegend(categories, meta = CATEGORY, { hideEmpty = false, href } = {}) {
  const keys = Object.keys(meta).filter((c) => !hideEmpty || categories[c]);
  return html`<ul class="legend">${keys.map((c) => {
    const inner = html`<span class="dot tone-${meta[c].tone}"></span><span class="legend-label">${meta[c].label}</span>
      <strong>${fmtInt(categories[c] || 0)}</strong>`;
    const link = href ? href(c) : null;
    return html`<li title="${meta[c].hint || ""}">${link ? html`<a href="${link}">${inner}</a>` : inner}</li>`;
  })}</ul>`;
}

export function freshnessBadge(library) {
  const scan = library.last_successful_scan;
  const map = {
    current: ["Current", "success"], stale: ["Stale", "warning"], partial: ["Partial", "warning"],
    unavailable: ["Never scanned", "muted"], refreshing: ["Refreshing", "info"],
  };
  const [label, tone] = map[library.freshness] || [library.freshness, "muted"];
  const when = scan ? `Last successful scan ${fmtDate(scan.finished_at)}` : "No successful scan yet";
  return html`<span class="freshness">${badge(label, tone, when, "badge-dot")}<span title="${when}">${scan ? `Scanned ${fmtRelative(scan.finished_at)}` : ""}</span></span>`;
}

export function emptyState(title, body, action = "", iconName = "inbox") {
  return html`<div class="empty-state"><div class="empty-icon">${icon(iconName, { size: 22 })}</div>
    <h3>${title}</h3><p>${body}</p>${action}</div>`;
}

export function loadingState(label = "Loading…") {
  return html`<div class="loading" role="status">${icon("spinner", { size: 18 })}<span>${label}</span></div>`;
}

export function skeletonRows(count = 6) {
  const widths = ["w-80", "w-60", "w-40"];
  return html`<div class="skeleton-rows" role="status" aria-label="Loading">${Array.from({ length: count },
    (_v, i) => html`<div class="skeleton ${widths[i % 3]}"></div>`)}</div>`;
}

export function errorBox(message, details = "") {
  return html`<div class="callout callout-danger" role="alert">${icon("alert")}<div>${message}
    ${details ? html`<details><summary>Technical details</summary><div class="small mono">${details}</div></details>` : ""}</div></div>`;
}

export function callout(tone, content) {
  const ic = tone === "danger" || tone === "warning" ? "alert" : tone === "success" ? "checkCircle" : "info";
  return html`<div class="callout callout-${tone}">${icon(ic)}<div>${content}</div></div>`;
}

/** Consistent page header: title, optional description, meta line and contextual actions. */
export function pageHeader({ title, description = "", meta = "", actions = "", back = null }) {
  return html`<header class="page-header"><div class="page-heading">
      ${back ? html`<a class="back-link" href="${back.href}">${icon("arrowLeft", { size: 14 })}${back.label}</a>` : ""}
      <h1>${title}</h1>
      ${description ? html`<p class="page-desc">${description}</p>` : ""}
      ${meta ? html`<div class="page-meta">${meta}</div>` : ""}
    </div>${actions ? html`<div class="page-actions">${actions}</div>` : ""}</header>`;
}

/** Footer pagination for server-paged lists. */
export function pager({ page, pages, total, pageSize, noun = "items" }) {
  const first = total ? (page - 1) * pageSize + 1 : 0;
  const last = Math.min(total, page * pageSize);
  return html`<div class="pager"><span class="pager-info" data-result-total="${total}">${total
      ? html`Showing <strong class="nums">${fmtInt(first)}–${fmtInt(last)}</strong> of <strong class="nums">${fmtInt(total)}</strong> ${noun}`
      : html`No ${noun}`}</span>
    ${pages > 1 ? html`<div class="pager-controls">
      <button class="btn btn-sm" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""} aria-label="Previous page">${icon("chevronLeft", { size: 16 })}Previous</button>
      <span class="page-of">Page ${fmtInt(page)} of ${fmtInt(pages)}</span>
      <button class="btn btn-sm" data-page="${page + 1}" ${page >= pages ? "disabled" : ""} aria-label="Next page">Next${icon("chevronRight", { size: 16 })}</button>
    </div>` : ""}</div>`;
}

// ======================================================================= tabs
// WAI-ARIA tabs with automatic activation: arrows / Home / End move between tabs.

export function tabList({ id, tabs, active, label, attr = "data-tab" }) {
  return html`<div class="tabs" role="tablist" aria-label="${label}">${tabs.map((t) => html`<button type="button" role="tab"
      class="tab" id="${id}-tab-${t.key}" aria-controls="${id}-panel-${t.key}" aria-selected="${String(t.key === active)}"
      tabindex="${t.key === active ? "0" : "-1"}" ${attrs({ [attr]: t.key })}>${t.icon ? icon(t.icon, { size: 16 }) : ""}${t.label}${
      t.count !== undefined && t.count !== null ? html`<span class="count">${fmtInt(t.count)}</span>` : ""}</button>`)}</div>`;
}

export function tabPanel(id, key, active, content) {
  return html`<section class="tab-panel" id="${id}-panel-${key}" role="tabpanel" aria-labelledby="${id}-tab-${key}"
    tabindex="0" data-panel="${key}" ${key === active ? "" : "hidden"}>${content}</section>`;
}

export function selectTab(tab, { focus = false } = {}) {
  const list = tab.closest("[role=tablist]");
  if (!list) return;
  for (const other of $all("[role=tab]", list)) {
    const selected = other === tab;
    other.setAttribute("aria-selected", String(selected));
    other.tabIndex = selected ? 0 : -1;
    const panel = document.getElementById(other.getAttribute("aria-controls"));
    if (panel) panel.hidden = !selected;
  }
  if (focus) tab.focus();
  tab.dispatchEvent(new CustomEvent("tabchange", { bubbles: true, detail: { tab } }));
}

/** Wire every tablist under ``root``; ``onChange(key, tab)`` runs after a selection. */
export function bindTabs(root, onChange) {
  const offs = [
    on(root, "click", "[role=tab]", (_ev, tab) => {
      if (tab.getAttribute("aria-selected") !== "true") selectTab(tab);
    }),
    on(root, "keydown", "[role=tab]", (ev, tab) => {
      const tabs = $all("[role=tab]", tab.closest("[role=tablist]"));
      const index = tabs.indexOf(tab);
      const next = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: tabs.length - 1 }[ev.key];
      if (next === undefined) return;
      ev.preventDefault();
      selectTab(tabs[(next + tabs.length) % tabs.length], { focus: true });
    }),
  ];
  if (onChange) {
    const listener = (ev) => onChange(ev.detail.tab.getAttribute("aria-controls").split("-panel-").pop(), ev.detail.tab);
    root.addEventListener("tabchange", listener);
    offs.push(() => root.removeEventListener("tabchange", listener));
  }
  return () => offs.forEach((off) => off());
}

// ======================================================================= menus
// Dropdown menus: a trigger button followed by a role=menu popover. The popover is
// fixed-positioned so table scroll containers and dialogs never clip it. Item clicks
// reach the view's own delegated handlers (the menu stays inside the view's DOM).

export function menuButton({ label, iconName = "more", text = "", items, btnClass = "btn btn-ghost btn-icon btn-sm", attrsMap = {} }) {
  return html`<div class="menu-wrap"><button type="button" class="${btnClass}" data-menu-trigger aria-haspopup="menu"
      aria-expanded="false" aria-label="${label}" title="${label}" ${attrs(attrsMap)}>${iconName ? icon(iconName, { size: 16 }) : ""}${text}</button>
    <div class="menu" role="menu" aria-label="${label}" hidden>${items.filter(Boolean).map(menuItem)}</div></div>`;
}

function menuItem(item) {
  if (item.sep) return html`<div class="menu-sep" role="separator"></div>`;
  if (item.heading) return html`<div class="menu-label" role="presentation">${item.heading}</div>`;
  const role = item.checked !== undefined ? "menuitemradio" : "menuitem";
  const common = {
    role, class: `menu-item${item.danger ? " danger" : ""}`, tabindex: "-1", title: item.title || null,
    "aria-checked": item.checked !== undefined ? String(Boolean(item.checked)) : null,
    "aria-disabled": item.disabled ? "true" : null, ...(item.attrs || {}),
  };
  const body = html`${icon(item.checked ? "check" : item.icon || "chevronRight", { size: 16 })}<span>${item.label}</span>${
    item.hint ? html`<span class="menu-hint">${item.hint}</span>` : ""}`;
  if (item.href && !item.disabled) {
    return html`<a ${attrs({ ...common, href: item.href, download: item.download ? "" : null })}>${body}</a>`;
  }
  return html`<button type="button" ${attrs({ ...common, disabled: Boolean(item.disabled) })}>${body}</button>`;
}

let openMenu = null;

// Navigation generation: async flows that end in a dialog check it so a slow
// request never opens a dialog over the page the user has since moved to.
let navGeneration = 0;

/** Called by the router on every navigation and on sign-out. */
export function navigated() {
  navGeneration += 1;
}

/** Snapshot of the current page; `stale()` turns true once the user navigates. */
export function pageToken() {
  const generation = navGeneration;
  return { stale: () => generation !== navGeneration };
}

function closeMenu({ restoreFocus = false } = {}) {
  if (!openMenu) return;
  const { trigger, menu } = openMenu;
  menu.hidden = true;
  trigger.setAttribute("aria-expanded", "false");
  openMenu = null;
  if (restoreFocus && trigger.isConnected) trigger.focus();
}

function positionMenu(trigger, menu) {
  const rect = trigger.getBoundingClientRect();
  menu.style.setProperty("visibility", "hidden");
  menu.hidden = false;
  const width = menu.offsetWidth;
  const height = menu.offsetHeight;
  const below = rect.bottom + 4 + height <= window.innerHeight - 8 || rect.top - height - 4 < 8;
  const top = below ? rect.bottom + 4 : rect.top - height - 4;
  let left = rect.right - width;
  if (left < 8) left = Math.min(rect.left, window.innerWidth - width - 8);
  menu.style.setProperty("top", `${Math.max(8, top)}px`);
  menu.style.setProperty("left", `${Math.max(8, left)}px`);
  menu.style.removeProperty("visibility");
}

function menuItems(menu) {
  return $all(".menu-item:not([aria-disabled=true]):not(:disabled)", menu);
}

/** Install the global menu behaviour once (click, keyboard, outside click, scroll). */
export function initMenus() {
  document.addEventListener("click", (ev) => {
    const trigger = ev.target.closest("[data-menu-trigger]");
    if (trigger) {
      const menu = trigger.nextElementSibling;
      const wasOpen = openMenu && openMenu.trigger === trigger;
      closeMenu();
      if (!wasOpen && menu) {
        positionMenu(trigger, menu);
        trigger.setAttribute("aria-expanded", "true");
        openMenu = { trigger, menu };
        if (ev.detail === 0) menuItems(menu)[0]?.focus(); // keyboard activation
      }
      return;
    }
    if (openMenu && ev.target.closest(".menu-item")) {
      // Let the item's own handler run first, then close. Focus goes back to the
      // trigger unless the item moved it elsewhere (for example into a dialog).
      const { menu } = openMenu;
      setTimeout(() => closeMenu({ restoreFocus: menu.contains(document.activeElement) }), 0);
      return;
    }
    if (openMenu && !ev.target.closest(".menu")) closeMenu();
  });
  document.addEventListener("keydown", (ev) => {
    if (!openMenu) {
      const trigger = ev.target.closest?.("[data-menu-trigger]");
      if (trigger && (ev.key === "ArrowDown" || ev.key === "ArrowUp")) {
        ev.preventDefault();
        trigger.click();
        const items = menuItems(trigger.nextElementSibling);
        (ev.key === "ArrowUp" ? items[items.length - 1] : items[0])?.focus();
      }
      return;
    }
    const items = menuItems(openMenu.menu);
    const index = items.indexOf(document.activeElement);
    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      closeMenu({ restoreFocus: true });
    } else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      const step = ev.key === "ArrowDown" ? 1 : -1;
      items[(index + step + items.length) % items.length]?.focus();
    } else if (ev.key === "Home" || ev.key === "End") {
      ev.preventDefault();
      (ev.key === "Home" ? items[0] : items[items.length - 1])?.focus();
    } else if (ev.key === "Tab") {
      closeMenu();
    }
  }, true);
  window.addEventListener("resize", () => closeMenu());
  document.addEventListener("scroll", (ev) => {
    if (openMenu && !openMenu.menu.contains(ev.target)) closeMenu();
  }, true);
}

// ======================================================================= toasts

/** Toasts show in the topmost open dialog (dialogs sit in the top layer), else on the page. */
function toastRegion() {
  const dialogs = document.querySelectorAll("dialog[open]");
  return dialogs[dialogs.length - 1]?.querySelector(":scope > [data-toasts]") || $("#toasts");
}

export function toast(message, tone = "info") {
  const region = toastRegion();
  const node = document.createElement("div");
  node.className = `toast toast-${tone}`;
  node.setAttribute("role", tone === "danger" ? "alert" : "status");
  setHTML(node, html`${icon(tone === "danger" ? "alert" : tone === "success" ? "checkCircle" : "info")}<span>${message}</span>`);
  region.appendChild(node);
  setTimeout(() => node.classList.add("leaving"), tone === "danger" ? 7000 : 4500);
  setTimeout(() => node.remove(), tone === "danger" ? 7500 : 5000);
}

// ======================================================================= dialogs

let modalSeq = 0;

/**
 * Native modal <dialog>: focus is trapped by the browser, Escape closes, and focus
 * returns to the element that opened it. ``tabs`` and ``footer`` render outside the
 * scrolling body so they stay visible.
 */
export function openModal({ title, subtitle = "", body, wide = false, tabs = "", footer = "", onClose, label = "" }) {
  const dialog = document.createElement("dialog");
  const id = `modal-${++modalSeq}`;
  // A dialog opened from a menu item returns focus to the menu's trigger.
  const active = document.activeElement;
  const menuTrigger = active?.closest?.(".menu")?.previousElementSibling;
  const opener = menuTrigger?.matches?.("[data-menu-trigger]") ? menuTrigger : active;
  dialog.className = `modal${wide ? " modal-wide" : ""}${tabs ? " has-tabs" : ""}`;
  dialog.setAttribute("aria-labelledby", `${id}-title`);
  setHTML(dialog, html`<header class="modal-header"><div class="modal-heading"><h2 id="${id}-title">${title}</h2>
        ${subtitle ? html`<div class="modal-sub">${subtitle}</div>` : ""}</div>
      <button type="button" class="btn btn-ghost btn-icon btn-sm" data-close aria-label="Close ${label || "dialog"}">${icon("x")}</button></header>
      ${tabs ? html`<div class="modal-tabs">${tabs}</div>` : ""}
      <div class="modal-body"></div>
      ${footer ? html`<footer class="modal-footer">${footer}</footer>` : ""}
      <div class="toasts" data-toasts aria-live="polite"></div>`);
  const content = dialog.querySelector(".modal-body");
  if (body) setHTML(content, body);
  document.body.appendChild(dialog);
  const close = () => {
    if (dialog.open) dialog.close();
  };
  dialog.addEventListener("close", () => {
    // Toasts still showing move to the dialog below, or to the page.
    const pending = [...dialog.querySelectorAll(":scope > [data-toasts] > .toast")];
    dialog.remove();
    if (pending.length) toastRegion().append(...pending);
    if (onClose) onClose();
    // Focus goes back to the opener (a no-op if it sits under another open dialog).
    if (opener && opener.isConnected && typeof opener.focus === "function") opener.focus({ preventScroll: true });
  });
  dialog.addEventListener("click", (ev) => {
    if (ev.target === dialog || ev.target.closest("[data-close]")) close();
  });
  dialog.showModal();
  return { dialog, content, footer: dialog.querySelector(".modal-footer"), close };
}

/** Styled replacement for window.confirm: resolves true only on explicit confirmation. */
export function confirmDialog({ title, body, confirmLabel = "Confirm", tone = "primary", iconName = "check" }) {
  return new Promise((resolve) => {
    let answer = false;
    const modal = openModal({
      title,
      body: html`<div class="stack-sm">${body}</div>`,
      footer: html`<button type="button" class="btn btn-ghost" data-close>Cancel</button>
        <button type="button" class="btn ${tone === "danger" ? "btn-danger" : "btn-primary"}" data-confirm-yes>${icon(iconName, { size: 16 })} ${confirmLabel}</button>`,
      onClose: () => resolve(answer),
    });
    modal.footer.querySelector("[data-confirm-yes]").addEventListener("click", () => {
      answer = true;
      modal.close();
    });
    modal.footer.querySelector("[data-confirm-yes]").focus();
  });
}

// ======================================================================= plans

function planEntriesTable(plan) {
  const isExtract = plan.kind === "extract";
  const withCoverage = !isExtract && plan.entries.some((e) => e.coverage);
  const rows = plan.entries.slice(0, 500);
  return html`<div class="table-wrap plan-table"><table class="table compact">
    <thead><tr><th>Status</th>${withCoverage ? html`<th>Coverage</th>` : ""}<th>${isExtract ? "Video" : "Item"}</th><th>Details</th>
      ${isExtract ? html`<th>Track</th>` : html`<th class="num">Entries</th><th class="num">Est. cost</th>`}</tr></thead>
    <tbody>${rows.map((e) => html`<tr data-entry-status="${e.status}">
      <td>${decisionBadge(e.status)}</td>
      ${withCoverage ? html`<td>${e.coverage ? coverageBadge(e.coverage.status, e.coverage.reason) : "—"}</td>` : ""}
      <td class="wrap">${e.label}</td>
      <td class="wrap small">${e.reason || (e.output_name ? html`→ <code>${e.output_name}</code>` : "")}
        ${e.reason && e.output_name ? html`<div class="muted">→ <code>${e.output_name}</code></div>` : ""}</td>
      ${isExtract
        ? html`<td class="small">${e.track ? `#${e.track.stream_index} · ${e.track.codec}${e.track.raw_language_tag ? ` · ${e.track.raw_language_tag}` : ""}${e.track.title ? ` · ${e.track.title}` : ""}` : "—"}
            ${e.variant && e.variant !== "standard" ? badge(e.variant === "sdh" ? "SDH" : e.variant, "violet") : ""}</td>`
        : html`<td class="num">${e.entries ? fmtInt(e.entries) : "—"}</td><td class="num">${e.status === "TRANSLATE" ? fmtUSD(e.est_cost_usd) : "—"}</td>`}
    </tr>`)}</tbody></table>
    ${plan.entries.length > rows.length ? html`<p class="muted small">Showing first ${rows.length} of ${plan.entries.length} entries.</p>` : ""}
  </div>`;
}

const TIER_TONE = {
  exact_file: "success", release_exact: "info", release_similar: "info", identity_only: "muted",
  uncertain_identity: "warning", excluded: "danger",
};

export function tierBadge(candidate) {
  return badge(candidate.tier_label || candidate.tier, TIER_TONE[candidate.tier] || "muted", "", "badge-wrap");
}

export function fmtOffset(ms) {
  if (!ms) return "0.000 s";
  return `${ms > 0 ? "+" : "−"}${(Math.abs(ms) / 1000).toFixed(3)} s`;
}

export function allowanceText(allowance) {
  if (!allowance || allowance.remaining === null || allowance.remaining === undefined) return "unknown";
  return `${fmtInt(allowance.remaining)}${allowance.allowed ? ` of ${fmtInt(allowance.allowed)}` : ""}`;
}

const ENTRY_STATUS = {
  SKIP: ["Skip", "muted"], DOWNLOAD: ["Download", "success"], SEARCH: ["Search", "success"], READY: ["Ready", "success"],
  ANALYZE: ["Analyze", "success"], NO_TARGET: ["No subtitle", "muted"], REVIEW: ["Choose individually", "warning"],
};

function simpleEntries(plan, detail, { cards = false } = {}) {
  const rows = plan.entries.slice(0, 500);
  return html`<div class="table-wrap plan-table"><table class="table compact ${cards ? "table-cards" : ""}">
    <thead><tr><th>Status</th><th>Item</th><th>Details</th></tr></thead>
    <tbody>${rows.map((e) => html`<tr data-entry-status="${e.status}">
      <td>${badge(...(ENTRY_STATUS[e.status] || ["Ready", "success"]))}</td>
      <td class="wrap" data-label="Item">${e.label}</td>
      <td class="wrap small" data-label="Details">${detail(e)}</td></tr>`)}</tbody></table>
    ${plan.entries.length > rows.length ? html`<p class="muted small">Showing first ${rows.length} of ${plan.entries.length} entries.</p>` : ""}</div>`;
}

function specialPlanBody(plan) {
  const t = plan.totals || {};
  if (plan.kind === "timing_adjust") {
    const timing = plan.timing || {};
    return html`<div class="stat-row">
        <div class="stat stat-accent"><span>Offset</span><strong data-stat="offset">${fmtOffset(plan.offset_ms)}</strong></div>
        <div class="stat"><span>Direction</span><strong>${plan.direction === "delay" ? "Later (delay)" : "Earlier (advance)"}</strong></div>
        <div class="stat"><span>Entries</span><strong>${fmtInt(t.entries)}</strong></div>
        <div class="stat"><span>Clamped at 0</span><strong>${fmtInt(t.clamped)}</strong></div>
        <div class="stat"><span>Cost</span><strong>No OpenAI calls</strong></div></div>
      <p class="small">Subtitle <code>${plan.subtitle.filename}</code> (${plan.subtitle.language?.label || "?"}) ·
        encoding ${timing.encoding || "?"}</p>`;
  }
  if (plan.kind === "subtitle_restore") {
    return html`<div class="stat-row">
        <div class="stat"><span>Backup</span><strong><code>${plan.backup.backup_id.slice(0, 8)}</code></strong></div>
        <div class="stat"><span>Backup taken</span><strong>${fmtDate(plan.backup.created_at)}</strong></div>
        <div class="stat"><span>Backup size</span><strong>${fmtInt(plan.backup.size)} B</strong></div>
        <div class="stat"><span>Current file</span><strong>${plan.current.exists ? `${fmtInt(plan.current.size)} B` : "missing"}</strong></div></div>
      <p class="small">Restore <code>${plan.subtitle.filename}</code> to the version saved ${fmtDate(plan.backup.created_at)}
        (${plan.backup.reason}).</p>`;
  }
  if (plan.kind === "subtitle_delete") {
    const v = plan.subtitle.verification;
    return html`<div class="stat-row" data-delete-facts>
        <div class="stat"><span>Media item</span><strong data-stat="item">${plan.item.label}</strong></div>
        <div class="stat stat-accent"><span>Subtitle</span><strong data-stat="file"><code>${plan.subtitle.filename}</code></strong></div>
        <div class="stat"><span>Size</span><strong>${fmtInt(plan.subtitle.size)} B</strong></div>
        <div class="stat"><span>Language</span><strong>${plan.subtitle.language?.label || "?"}</strong></div>
        <div class="stat"><span>Content check</span><strong>${v ? humanize(v.status) : "Not checked"}</strong></div></div>
      <p class="small">Coverage now: ${humanize(plan.coverage.before.status)} · after deletion: ${humanize(plan.coverage.after.status)}.
        SHA-256 <code>${plan.subtitle.sha256.slice(0, 12)}…</code></p>`;
  }
  if (plan.kind === "verify_language") {
    return html`<div class="stat-row">
        <div class="stat stat-accent"><span>To verify</span><strong data-stat="verify">${fmtInt(t.verify)}</strong></div>
        <div class="stat"><span>Skipped (no declared language)</span><strong>${fmtInt(t.skipped)}</strong></div>
        <div class="stat"><span>Cost</span><strong>Local only</strong><small>no OpenAI · no allowance</small></div></div>`;
  }
  if (plan.kind === "sync_analyze") {
    return html`<div class="stat-row">
        ${plan.batch ? html`<div class="stat"><span>Items in scope</span><strong>${fmtInt(t.items)}</strong></div>` : ""}
        <div class="stat stat-accent"><span>To analyze</span><strong data-stat="analyze">${fmtInt(t.analyze)}</strong></div>
        ${plan.batch ? html`<div class="stat"><span>Skipped</span><strong data-stat="skipped">${fmtInt(t.skipped)}</strong></div>
          <div class="stat"><span>Subtitle</span><strong>${plan.target.language_label}</strong><small>${plan.target.variant_label}</small></div>` : ""}
        <div class="stat"><span>Reference</span><strong>${plan.method_label}</strong></div>
        <div class="stat"><span>Cost</span><strong>Local only</strong><small>no OpenAI · no allowance</small></div></div>
      ${plan.batch ? "" : html`<p class="small">Subtitle <code>${plan.subtitle.filename}</code> · reference ${plan.reference_label}</p>`}`;
  }
  if (plan.kind === "sync_apply") {
    return html`<div class="stat-row">
        <div class="stat stat-accent"><span>To replace</span><strong data-stat="apply">${fmtInt(t.apply)}</strong><small>backup first</small></div>
        <div class="stat"><span>Skipped</span><strong data-stat="skipped">${fmtInt(t.skipped)}</strong></div>
        <div class="stat"><span>Cost</span><strong>No OpenAI calls</strong></div></div>`;
  }
  if (plan.kind === "provider_search") {
    return html`<div class="stat-row">
        <div class="stat"><span>Items in scope</span><strong>${fmtInt(t.items)}</strong></div>
        <div class="stat stat-accent"><span>To search</span><strong data-stat="search">${fmtInt(t.search)}</strong></div>
        <div class="stat"><span>Already covered</span><strong data-stat="covered">${fmtInt(t.covered)}</strong></div>
        <div class="stat"><span>Unidentified</span><strong>${fmtInt(t.unidentified)}</strong></div>
        <div class="stat"><span>Language</span><strong>${plan.language_label}</strong></div>
        <div class="stat"><span>Downloads</span><strong>None</strong></div></div>`;
  }
  if (plan.kind === "provider_download") {
    const allowance = plan.allowance || {};
    return html`<div class="stat-row">
        <div class="stat"><span>Items</span><strong>${fmtInt(t.items)}</strong></div>
        <div class="stat stat-accent"><span>To download</span><strong data-stat="download">${fmtInt(t.download)}</strong>
          <small>uses up to ${fmtInt(t.download)} from the allowance</small></div>
        <div class="stat"><span>Exact file matches</span><strong>${fmtInt(t.exact)}</strong></div>
        <div class="stat"><span>Already covered</span><strong>${fmtInt(t.covered)}</strong></div>
        <div class="stat"><span>Need a manual choice</span><strong data-stat="ambiguous">${fmtInt(t.ambiguous)}</strong></div>
        <div class="stat"><span>No result</span><strong>${fmtInt(t.none)}</strong></div>
        <div class="stat"><span>Not searched</span><strong>${fmtInt(t.not_searched)}</strong></div>
        <div class="stat"><span>Exists / errors</span><strong>${fmtInt((t.exists || 0) + (t.errors || 0))}</strong></div>
        <div class="stat"><span>Allowance remaining</span><strong data-stat="allowance">${allowanceText(allowance)}</strong>
          <small>${allowance.updated_at ? `last reported ${fmtRelative(allowance.updated_at)}` : "not reported by the provider"}</small></div></div>
      <p class="muted small">${plan.language_label} · ${plan.mode === "app" ? "saved for browser download (not next to the video)" : "saved next to the videos"}</p>`;
  }
  return null;
}

function specialEntries(plan) {
  if (plan.kind === "provider_download") {
    return simpleEntries(plan, (e) => e.status === "DOWNLOAD"
      ? html`${badge(e.provider.tier_label, e.provider.hash_match ? "success" : "info", "", "badge-wrap")}
        ${e.provider.explicit_choice ? badge("your choice", "muted") : ""}
        <div class="muted">file ${e.provider.file_id}${e.provider.release ? ` · ${e.provider.release}` : ""}</div>
        <div>→ <code>${e.output_name}</code></div>
        ${(e.provider.warnings || []).map((w) => html`<div class="text-warning">${w}</div>`)}`
      : e.reason);
  }
  if (plan.kind === "provider_search") {
    return simpleEntries(plan, (e) => e.reason);
  }
  if (plan.kind === "verify_language") {
    return simpleEntries(plan, (e) => html`Declared <code>${e.declared}</code>`, { cards: true });
  }
  if (plan.kind === "sync_analyze") {
    return simpleEntries(plan, (e) => html`${e.reason}${e.reference_label ? html`<div class="muted">Reference: ${e.reference_label}</div>` : ""}`,
      { cards: true });
  }
  if (plan.kind === "sync_apply") {
    return simpleEntries(plan, (e) => e.status === "READY"
      ? html`<strong>${fmtOffset(e.offset_ms)}</strong>${e.scale && Math.abs(e.scale - 1) > 1e-12 ? html` · ${e.scale_label}` : ""}
        <div class="muted">Reference: ${e.reference_label || "—"}</div>
        ${e.localized ? html`<div class="muted">Localized consistency: ${{ consistent: "consistent", ambiguous: "ambiguous (individual review)",
          insufficient: "insufficient evidence (individual review)" }[e.localized] || e.localized}</div>` : ""}
        <div>→ <code>${e.output_name}</code> (replaced after a verified backup)</div>`
      : e.reason, { cards: true });
  }
  return null;
}

function planFooterNote(plan) {
  return html`<p class="muted small">Plan #${plan.id} · created ${fmtDate(plan.created_at)} · expires ${fmtDate(plan.expires_at)}.
    Plans are read-only previews; nothing has been changed yet.</p>`;
}

export function planSummary(plan) {
  const special = specialPlanBody(plan);
  if (special) {
    const timing = plan.kind === "timing_adjust" ? timingPreviewTable(plan.timing) : "";
    return html`${special}
      ${plan.scope ? html`<p class="small" data-plan-scope><strong>Scope:</strong> ${scopeText(plan.scope)}</p>` : ""}
      ${(plan.blockers || []).map((b) => callout("danger", b))}
      ${(plan.warnings || []).map((w) => callout("warning", w))}
      ${(plan.notes || []).map((n) => callout("info", n))}
      ${timing}
      ${specialEntries(plan) || ""}
      ${planFooterNote(plan)}`;
  }
  return legacyPlanSummary(plan);
}

export function fmtTime(ms) {
  if (ms === null || ms === undefined) return "—";
  const sign = ms < 0 ? "−" : "";
  const v = Math.abs(ms);
  const h = Math.floor(v / 3600000);
  const m = Math.floor((v % 3600000) / 60000);
  const s = Math.floor((v % 60000) / 1000);
  return `${sign}${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(v % 1000).padStart(3, "0")}`;
}

/** Original vs adjusted timestamps (first entries plus every boundary case). */
export function timingPreviewTable(timing) {
  if (!timing) return "";
  const seen = new Set();
  const rows = [...(timing.preview || []), ...(timing.boundary || [])].filter((e) => !seen.has(e.index) && seen.add(e.index));
  return html`<div class="table-wrap plan-table"><table class="table compact" data-timing-preview>
    <thead><tr><th class="num">#</th><th>Original</th><th>Adjusted</th><th>Text</th></tr></thead>
    <tbody>${rows.map((e) => html`<tr class="${e.clamped || e.adjusted_end <= 0 ? "row-warn" : ""}">
      <td class="num muted">${e.index}</td>
      <td class="small mono nowrap">${fmtTime(e.original_start)} → ${fmtTime(e.original_end)}</td>
      <td class="small mono nowrap"><strong>${fmtTime(e.adjusted_start)} → ${fmtTime(e.adjusted_end)}</strong>
        ${e.clamped ? badge("clamped", "warning", "Started before 00:00:00,000; starts at zero, end kept") : ""}
        ${e.adjusted_end <= 0 ? badge("before zero", "danger") : ""}</td>
      <td class="small wrap">${e.text}</td></tr>`)}</tbody></table></div>`;
}

/** Warning for translation sources whose language could not be confirmed (text + icon, not color alone). */
export function languageReview(plan) {
  const review = plan.language_review;
  if (!review) return "";
  return html`<div class="callout callout-warning" data-language-review>${icon("alert")}<div>
    <strong>Language not confirmed for ${fmtInt(review.count)} subtitle(s).</strong> ${review.statement}
    <ul class="small">${review.files.map((f) => html`<li>${f.label}: ${f.reason}${f.detected ? ` (detected ${f.detected})` : ""}</li>`)}</ul></div></div>`;
}

function legacyPlanSummary(plan) {
  const t = plan.totals;
  const blockers = plan.blockers || [];
  const warnings = plan.warnings || [];
  const notes = plan.notes || [];
  const coverageStats = plan.coverage_policy && plan.kind === "batch_translate"
    ? html`<div class="stat" title="Brazilian Portuguese already available (external or embedded)"><span>Already covered</span><strong data-stat="covered">${fmtInt(t.covered || 0)}</strong></div>
        <div class="stat" title="Generic/partial/SDH-only Portuguese or conflicting metadata"><span>Needs review</span><strong data-stat="review">${fmtInt(t.review || 0)}</strong></div>
        <div class="stat" title="Embedded English only: extract English first"><span>Extract first</span><strong>${fmtInt(t.extract_first || 0)}</strong></div>
        <div class="stat" title="Embedded subtitles not inspected or inspection failed"><span>Discovery incomplete</span><strong data-stat="discovery">${fmtInt(t.discovery || 0)}</strong></div>`
    : "";
  const stats = plan.kind === "extract"
    ? html`<div class="stat-row">
        <div class="stat stat-accent"><span>Would extract</span><strong>${fmtInt(t.would_extract)}</strong></div>
        <div class="stat"><span>Skipped</span><strong>${fmtInt(t.skipped)}</strong></div>
        <div class="stat"><span>Cost</span><strong>No OpenAI calls</strong></div></div>`
    : html`<div class="stat-row">
        <div class="stat"><span>To translate</span><strong data-stat="eligible">${fmtInt(t.eligible)}</strong></div>
        <div class="stat"><span>Skipped (no cost)</span><strong>${fmtInt(t.skipped)}</strong></div>
        ${coverageStats}
        <div class="stat"><span>Ambiguous</span><strong>${fmtInt(t.ambiguous)}</strong></div>
        <div class="stat"><span>Errors</span><strong>${fmtInt(t.errors)}</strong></div>
        <div class="stat"><span>Subtitle entries</span><strong>${fmtInt(t.entries)}</strong></div>
        <div class="stat"><span>Batches</span><strong>${fmtInt(t.batches)}</strong></div>
        <div class="stat"><span>Est. input tokens</span><strong>${fmtInt(t.est_input_tokens)}</strong></div>
        <div class="stat"><span>Est. output tokens</span><strong>${fmtInt(t.est_output_tokens)}</strong></div>
        <div class="stat stat-accent"><span>Estimated cost</span><strong>${fmtUSD(t.est_cost_usd)}</strong><small>estimate, not OpenAI billing</small></div>
        <div class="stat"><span>Spending ceiling</span><strong>${plan.budget_usd ? fmtUSD(plan.budget_usd) : "none"}</strong></div>
      </div>`;
  return html`${stats}
    ${plan.settings ? html`<p class="muted small">Model <code>${plan.settings.model}</code> ·
      ${plan.settings.source_lang} → ${plan.settings.target_lang} · batch size ${plan.settings.batch_size}
      ${plan.pricing ? html` · $${plan.pricing.input}/$${plan.pricing.output} per 1M tokens (in/out)` : " · pricing unknown"}</p>` : ""}
    ${coverageDetails(plan)}
    ${blockers.map((b) => callout("danger", b))}
    ${warnings.map((w) => callout("warning", w))}
    ${languageReview(plan)}
    ${notes.map((n) => callout("info", n))}
    ${planEntriesTable(plan)}
    ${planFooterNote(plan)}`;
}

const VARIANT_TEXT = { sdh: "SDH", forced: "forced", commentary: "commentary" };

/** One line of coverage evidence (fields from engine/coverage.py ``evaluate_item``). */
export function evidenceText(ev) {
  const language = ev.language || "conflicting language metadata";
  const variant = VARIANT_TEXT[ev.variant] ? `, ${VARIANT_TEXT[ev.variant]}` : "";
  if (ev.kind === "external") {
    const content = { mismatch: " — text language does not match", match: " — language verified" }[ev.content] || "";
    return `External file ${ev.file}: ${language}${variant}${content}`;
  }
  if (ev.kind === "embedded") {
    const title = ev.title ? ` “${ev.title}”` : "";
    const tag = ev.raw_language_tag ? `tag ${ev.raw_language_tag}, ` : "";
    const conflict = ev.conflict ? ` (${ev.conflict})` : "";
    return `Embedded in ${ev.video}, stream #${ev.stream_index}${title}: ${language}${variant} `
      + `[${tag}${ev.codec || "unknown codec"}]${conflict}`;
  }
  if (ev.kind === "probe") {
    const what = ev.state === "error" ? "failed" : "not run yet";
    return `Embedded subtitle discovery ${what} for ${ev.video}${ev.error ? `: ${ev.error}` : ""}`;
  }
  return String(ev.kind || "");
}

/** Existing subtitles found for a single-item translation plan. */
function coverageDetails(plan) {
  if (plan.kind !== "translate") return "";
  const entry = plan.entries[0];
  const coverage = entry && entry.coverage;
  if (!coverage) return "";
  const evidence = coverage.evidence || [];
  return html`<div class="coverage-summary" data-plan-coverage>
    <p><strong>Existing subtitle coverage:</strong> ${coverageBadge(coverage.status, coverage.reason)}
      <span class="small">${coverage.reason}</span></p>
    ${evidence.length ? html`<ul class="small evidence-list">${evidence.map((ev) => html`<li>${evidenceText(ev)}</li>`)}</ul>` : ""}
    ${(coverage.notes || []).map((n) => html`<p class="muted small">${n}</p>`)}
  </div>`;
}

/**
 * Show a plan and, if executable, require explicit confirmation before creating the job.
 * The idempotency key is generated once per dialog, so double clicks, retries and
 * reconnects can never create a second job for the same confirmation.
 */
const PLAN_TITLE = {
  extract: "Extraction plan",
  translate: "Translation plan",
  batch_translate: "Translation plan",
  timing_adjust: "Timing adjustment plan",
  subtitle_restore: "Restore plan",
  subtitle_delete: "Delete subtitle?",
  provider_search: "OpenSubtitles search plan",
  provider_download: "OpenSubtitles download plan",
  sync_analyze: "Auto Sync analysis plan",
  sync_apply: "Auto Sync apply plan",
  verify_language: "Language verification plan",
};

// What a confirmed plan can affect: shown next to the title so cost is never a surprise.
const PLAN_COST = {
  extract: ["Local files · no cost", "info"],
  translate: ["Paid · OpenAI (estimate)", "warning"],
  batch_translate: ["Paid · OpenAI (estimate)", "warning"],
  timing_adjust: ["Local files · backup first", "info"],
  subtitle_restore: ["Local files · backup first", "info"],
  subtitle_delete: ["Local files · backup first", "warning"],
  provider_search: ["Read-only · no allowance", "muted"],
  provider_download: ["Uses OpenSubtitles allowance", "violet"],
  sync_analyze: ["Local processing · no files changed", "teal"],
  sync_apply: ["Local files · backup first", "info"],
  verify_language: ["Read-only · no cost", "teal"],
};

function acknowledgment(plan) {
  const t = plan.totals || {};
  if (plan.kind === "timing_adjust") {
    return html`<label class="check"><input type="checkbox" name="ack" required>
      <span>Replace <code>${plan.subtitle.filename}</code> with the version shifted by <strong>${fmtOffset(plan.offset_ms)}</strong>.
      The current file is backed up to application storage and verified first; it can be restored later.
      No OpenAI requests are made.</span></label>`;
  }
  if (plan.kind === "subtitle_restore") {
    return html`<label class="check"><input type="checkbox" name="ack" required>
      <span>Replace the current <code>${plan.subtitle.filename}</code> with the backup from ${fmtDate(plan.backup.created_at)}.
      The current version is backed up and verified first.</span></label>`;
  }
  if (plan.kind === "subtitle_delete") {
    return html`<p data-delete-text>The selected subtitle will be removed from your media library.
      A verified backup will be created before deletion. You can restore the subtitle from History.
      No video files will be modified.</p>
      <label class="check"><input type="checkbox" name="ack" required>
      <span>Delete <code>${plan.subtitle.filename}</code> from <strong>${plan.item.label}</strong> after a verified backup.</span></label>`;
  }
  if (plan.kind === "verify_language") {
    return html`<label class="check"><input type="checkbox" name="ack" required>
      <span>Read ${fmtInt(t.verify)} subtitle(s) and detect their language. Nothing in the library changes; no OpenAI
      requests, no OpenSubtitles allowance, no translation, download, deletion or extraction.</span></label>`;
  }
  if (plan.kind === "sync_analyze") {
    return html`<label class="check"><input type="checkbox" name="ack" required>
      <span>Analyze ${fmtInt(t.analyze)} subtitle(s) locally with FFsubsync. Videos and subtitles are only read; nothing in
      the library changes. No OpenAI requests and no OpenSubtitles allowance.</span></label>`;
  }
  if (plan.kind === "sync_apply") {
    const review = plan.review;
    return html`${review ? html`<div class="callout callout-warning" data-review-required>${icon("alert")}<div>
        <strong>Individual review: ${review.label.toLowerCase()}.</strong> ${review.summary}
        <div class="small">Play the video with the synchronized copy, especially the sections marked in the result, before or
        after replacing. The backup below allows restoring the current file.</div></div></div>
      <label class="check override-ack" data-review-ack><input type="checkbox" name="review_ack" required>
        <span><strong>I reviewed this result individually.</strong> ${review.statement}</span></label>` : ""}
      <label class="check"><input type="checkbox" name="ack" required>
      <span>Replace <strong>${fmtInt(t.apply)}</strong> subtitle file(s) with the reviewed synchronized version(s).
      Each current file is backed up to application storage and verified first, and is checked again right before it is
      replaced; it can be restored from its history. No OpenAI requests are made.</span></label>`;
  }
  if (plan.kind === "provider_search") {
    return html`<label class="check"><input type="checkbox" name="ack" required>
      <span>Search OpenSubtitles for ${fmtInt(t.search)} item(s). Searching does not download anything and does not use
      download allowance; only the metadata listed above is sent.</span></label>`;
  }
  if (plan.kind === "provider_download") {
    return html`<label class="check"><input type="checkbox" name="ack" required>
      <span>Use up to <strong>${fmtInt(t.download)}</strong> OpenSubtitles download(s) from the allowance
      (remaining: ${allowanceText(plan.allowance)}) and ${plan.mode === "app" ? "keep the files for browser download"
        : html`write ${fmtInt(t.download)} new subtitle file(s) next to the videos`}. Existing subtitles are never overwritten,
      failed items are never replaced by another subtitle, and nothing is translated.</span></label>`;
  }
  return null;
}

export function confirmPlan(plan, { onStarted } = {}) {
  const special = acknowledgment(plan);
  const paid = !special && plan.kind !== "extract";
  const idempotencyKey = randomKey();
  const cost = plan.totals?.est_cost_usd;
  const extension = plan.language === "pt-BR" ? ".pt-BR.srt" : ".en.srt";
  const override = plan.override;
  const [costLabel, costTone] = PLAN_COST[plan.kind] || ["", "muted"];
  const deleting = plan.kind === "subtitle_delete";
  const modal = openModal({
    title: PLAN_TITLE[plan.kind] || "Plan",
    subtitle: html`${costLabel ? badge(costLabel, costTone) : ""}${plan.executable ? badge("Review before confirming", "outline")
      : badge("Not executable", "danger")}`,
    wide: true,
    body: html`${planSummary(plan)}
      ${plan.executable ? html`<form class="confirm-form" data-confirm>
        ${override ? html`<label class="check override-ack">
          <input type="checkbox" name="override_ack" required>
          <span><strong>Retranslate anyway.</strong> I understand that this item already has
          target-language subtitles (${override.reason}) and that this paid translation is normally
          unnecessary. If those subtitles change before the job runs, it will not translate.</span></label>` : ""}
        ${plan.language_review ? html`<label class="check override-ack"><input type="checkbox" name="language_ack" required>
          <span><strong>Language not confirmed.</strong> I reviewed the warning above and still want to send
          ${plan.language_review.count === 1 ? "this subtitle" : "these subtitles"} to a paid translation.</span></label>` : ""}
        ${special || (paid ? html`<label class="check">
          <input type="checkbox" name="ack" required>
          <span>I authorize OpenAI API calls for this plan. Estimated cost <strong>${fmtUSD(cost)}</strong>
          ${plan.budget_usd ? html`, stopping before the local estimated ceiling of <strong>${fmtUSD(plan.budget_usd)}</strong>` : ""}.
          Estimates are not OpenAI billing.</span></label>`
        : html`<label class="check"><input type="checkbox" name="ack" required>
          <span>Write ${fmtInt(plan.totals.would_extract)} new <code>${extension}</code> file(s) next to the videos.
          Videos and existing subtitles are never modified. No OpenAI requests are made.</span></label>`)}
        <div class="form-actions">
          <button type="button" class="btn btn-ghost" data-close>Cancel</button>
          <button type="submit" class="btn ${deleting ? "btn-danger" : "btn-primary"}">${icon(deleting ? "alert" : "play", { size: 16 })} ${deleting ? "Delete subtitle" : "Confirm and start"}</button>
        </div></form>` : html`<div class="form-actions"><button class="btn" data-close>Close</button></div>`}`,
  });
  const form = modal.content.querySelector("[data-confirm]");
  if (form) {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const button = form.querySelector("button[type=submit]");
      button.disabled = true;
      button.textContent = "Starting…";
      try {
        const result = await api.post("/api/jobs", {
          plan_id: plan.id, plan_hash: plan.plan_hash, confirm: true, idempotency_key: idempotencyKey,
          override_confirmed: Boolean(override && form.elements.override_ack?.checked),
          review_acknowledged: Boolean(plan.review && form.elements.review_ack?.checked),
          language_acknowledged: Boolean(plan.language_review && form.elements.language_ack?.checked),
        });
        modal.close();
        toast(result.created ? `Job #${result.job.id} started` : `Job #${result.job.id} was already started`, "success");
        if (onStarted) onStarted(result.job);
      } catch (error) {
        button.disabled = false;
        button.textContent = deleting ? "Delete subtitle" : "Confirm and start";
        const box = document.createElement("div");
        setHTML(box, errorBox(error.message));
        form.prepend(box);
      }
    });
  }
  return modal;
}

export function bindCloseOnEscape(root, handler) {
  return on(root, "keydown", "*", (ev) => {
    if (ev.key === "Escape") handler();
  });
}
