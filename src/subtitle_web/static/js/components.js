import { api } from "./api.js";
import { $, fmtDate, fmtInt, fmtRelative, fmtUSD, html, on, percent, randomKey, setHTML } from "./dom.js";
import { icon } from "./icons.js";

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
  provider_search: "OpenSubtitles search",
  provider_download: "OpenSubtitles download",
};

// What a job can affect (from the server's job category).
export const JOB_CATEGORY = {
  read_only: { label: "Read-only", tone: "muted", hint: "Reads the library or searches the provider; writes no media files and uses no allowance" },
  local_write: { label: "Local files", tone: "info", hint: "Writes subtitle files on the NAS; no OpenAI requests, no provider allowance" },
  provider_quota: { label: "OpenSubtitles quota", tone: "violet", hint: "Each download uses OpenSubtitles download allowance; no OpenAI requests" },
  openai_paid: { label: "Paid · OpenAI", tone: "warning", hint: "Uses OpenAI API requests (estimated cost)" },
};

export function jobCategoryBadge(job) {
  const meta = JOB_CATEGORY[job.category] || (job.paid ? JOB_CATEGORY.openai_paid : JOB_CATEGORY.read_only);
  return badge(meta.label, meta.tone, meta.hint);
}

// Advisory recommended action (server: recommend.py). Never performs anything.
export const RECOMMENDATION = {
  none: { tone: "success", short: "Nothing to do" },
  use_embedded: { tone: "success", short: "Embedded PT-BR" },
  review: { tone: "warning", short: "Review" },
  discover: { tone: "muted", short: "Discover embedded" },
  search_provider: { tone: "info", short: "Search OpenSubtitles" },
  wait_search: { tone: "info", short: "Searching…" },
  download: { tone: "violet", short: "Download subtitle" },
  choose_download: { tone: "violet", short: "Choose subtitle" },
  translate: { tone: "info", short: "Translate" },
  extract_en: { tone: "violet", short: "Extract English" },
  manual: { tone: "muted", short: "Manual" },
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

export function badge(text, tone = "muted", title = "") {
  return html`<span class="badge badge-${tone}" title="${title}">${text}</span>`;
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
  return badge(meta.label, meta.tone, reason || meta.hint);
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
  return badge(meta.label, meta.tone);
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

export function progressBar(done, total, { label = "", indeterminate = false } = {}) {
  const pct = percent(done, total);
  return html`<div class="progress ${indeterminate ? "indeterminate" : ""}" role="progressbar"
      aria-valuemin="0" aria-valuemax="100" aria-valuenow="${indeterminate ? "" : pct}"
      aria-label="${label || "Progress"}">
      <div class="progress-bar" data-pct="${indeterminate ? 35 : pct}"></div>
    </div>`;
}

export function coverageBar(categories, total, meta = CATEGORY, label = "Coverage distribution") {
  if (!total) return html`<div class="coverage-bar empty"><span>No items indexed</span></div>`;
  return html`<div class="coverage-bar" role="img" aria-label="${label}">
    ${Object.keys(meta).filter((c) => categories[c]).map((c) => html`<span
      class="seg tone-${meta[c].tone}" data-w="${((categories[c] / total) * 100).toFixed(2)}"
      title="${meta[c].label}: ${categories[c]}"></span>`)}
  </div>`;
}

export function coverageLegend(categories, meta = CATEGORY, { hideEmpty = false } = {}) {
  const keys = Object.keys(meta).filter((c) => !hideEmpty || categories[c]);
  return html`<ul class="legend">${keys.map((c) => html`<li title="${meta[c].hint || ""}">
      <span class="dot tone-${meta[c].tone}"></span>${meta[c].label}
      <strong>${fmtInt(categories[c] || 0)}</strong></li>`)}</ul>`;
}

export function freshnessBadge(library) {
  const scan = library.last_successful_scan;
  const map = {
    current: ["Current", "success"], stale: ["Stale", "warning"], partial: ["Partial", "warning"],
    unavailable: ["Never scanned", "muted"], refreshing: ["Refreshing", "info"],
  };
  const [label, tone] = map[library.freshness] || [library.freshness, "muted"];
  const when = scan ? `Last successful scan ${fmtDate(scan.finished_at)}` : "No successful scan yet";
  return html`${badge(label, tone, when)} <span class="muted small" title="${when}">${scan ? fmtRelative(scan.finished_at) : ""}</span>`;
}

export function emptyState(title, body, action = "") {
  return html`<div class="empty-state">${icon("info", { size: 28 })}<h3>${title}</h3><p>${body}</p>${action}</div>`;
}

export function errorBox(message) {
  return html`<div class="callout callout-danger" role="alert">${icon("alert")}<div>${message}</div></div>`;
}

export function callout(tone, content) {
  const ic = tone === "danger" || tone === "warning" ? "alert" : "info";
  return html`<div class="callout callout-${tone}">${icon(ic)}<div>${content}</div></div>`;
}

// ---------------------------------------------------------------- toasts

export function toast(message, tone = "info") {
  const region = $("#toasts");
  const node = document.createElement("div");
  node.className = `toast toast-${tone}`;
  node.setAttribute("role", tone === "danger" ? "alert" : "status");
  setHTML(node, html`${icon(tone === "danger" ? "alert" : tone === "success" ? "check" : "info")}<span>${message}</span>`);
  region.appendChild(node);
  setTimeout(() => node.classList.add("leaving"), 4500);
  setTimeout(() => node.remove(), 5000);
}

// ---------------------------------------------------------------- modal

export function openModal({ title, body, wide = false, onClose }) {
  const dialog = document.createElement("dialog");
  dialog.className = `modal ${wide ? "modal-wide" : ""}`;
  dialog.setAttribute("aria-labelledby", "modal-title");
  setHTML(dialog, html`<header class="modal-header"><h2 id="modal-title">${title}</h2>
      <button class="btn btn-ghost btn-icon" data-close aria-label="Close">${icon("x")}</button></header>
      <div class="modal-body"></div>`);
  const content = dialog.querySelector(".modal-body");
  if (body) setHTML(content, body);
  document.body.appendChild(dialog);
  const close = () => {
    if (dialog.open) dialog.close();
  };
  dialog.addEventListener("close", () => {
    dialog.remove();
    if (onClose) onClose();
  });
  dialog.addEventListener("click", (ev) => {
    if (ev.target === dialog || ev.target.closest("[data-close]")) close();
  });
  dialog.showModal();
  return { dialog, content, close };
}

// ---------------------------------------------------------------- plans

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
  return badge(candidate.tier_label || candidate.tier, TIER_TONE[candidate.tier] || "muted");
}

export function fmtOffset(ms) {
  if (!ms) return "0.000 s";
  return `${ms > 0 ? "+" : "−"}${(Math.abs(ms) / 1000).toFixed(3)} s`;
}

function allowanceText(allowance) {
  if (!allowance || allowance.remaining === null || allowance.remaining === undefined) return "unknown";
  return `${fmtInt(allowance.remaining)}${allowance.allowed ? ` of ${fmtInt(allowance.allowed)}` : ""}`;
}

function simpleEntries(plan, detail) {
  const rows = plan.entries.slice(0, 500);
  return html`<div class="table-wrap plan-table"><table class="table compact">
    <thead><tr><th>Status</th><th>Item</th><th>Details</th></tr></thead>
    <tbody>${rows.map((e) => html`<tr data-entry-status="${e.status}">
      <td>${badge(e.status === "SKIP" ? "Skip" : e.status === "DOWNLOAD" ? "Download" : e.status === "SEARCH" ? "Search" : "Ready",
        e.status === "SKIP" ? "muted" : "success")}</td>
      <td class="wrap">${e.label}</td>
      <td class="wrap small">${detail(e)}</td></tr>`)}</tbody></table>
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
    return html`<div class="stat-row">
        <div class="stat"><span>Items</span><strong>${fmtInt(t.items)}</strong></div>
        <div class="stat stat-accent"><span>To download</span><strong data-stat="download">${fmtInt(t.download)}</strong></div>
        <div class="stat"><span>Exact file matches</span><strong>${fmtInt(t.exact)}</strong></div>
        <div class="stat"><span>Already covered</span><strong>${fmtInt(t.covered)}</strong></div>
        <div class="stat"><span>Need a manual choice</span><strong data-stat="ambiguous">${fmtInt(t.ambiguous)}</strong></div>
        <div class="stat"><span>No result</span><strong>${fmtInt(t.none)}</strong></div>
        <div class="stat"><span>Not searched</span><strong>${fmtInt(t.not_searched)}</strong></div>
        <div class="stat"><span>Exists / errors</span><strong>${fmtInt((t.exists || 0) + (t.errors || 0))}</strong></div>
        <div class="stat"><span>Allowance remaining</span><strong data-stat="allowance">${allowanceText(plan.allowance)}</strong></div></div>
      <p class="muted small">${plan.language_label} · ${plan.mode === "app" ? "saved for browser download (not next to the video)" : "saved next to the videos"}</p>`;
  }
  return null;
}

function specialEntries(plan) {
  if (plan.kind === "provider_download") {
    return simpleEntries(plan, (e) => e.status === "DOWNLOAD"
      ? html`${badge(e.provider.tier_label, e.provider.hash_match ? "success" : "info")}
        ${e.provider.explicit_choice ? badge("your choice", "muted") : ""}
        <div class="muted">file ${e.provider.file_id}${e.provider.release ? ` · ${e.provider.release}` : ""}</div>
        <div>→ <code>${e.output_name}</code></div>
        ${(e.provider.warnings || []).map((w) => html`<div class="text-warning">${w}</div>`)}`
      : e.reason);
  }
  if (plan.kind === "provider_search") {
    return simpleEntries(plan, (e) => e.reason);
  }
  return null;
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
      <p class="muted small">Plan #${plan.id} · created ${fmtDate(plan.created_at)} · expires ${fmtDate(plan.expires_at)}.
        Plans are read-only previews; nothing has been changed yet.</p>`;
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
  return html`<div class="table-wrap"><table class="table compact" data-timing-preview>
    <thead><tr><th>#</th><th>Original</th><th>Adjusted</th><th>Text</th></tr></thead>
    <tbody>${rows.map((e) => html`<tr class="${e.clamped || e.adjusted_end <= 0 ? "row-warn" : ""}">
      <td class="muted">${e.index}</td>
      <td class="small mono">${fmtTime(e.original_start)} → ${fmtTime(e.original_end)}</td>
      <td class="small mono">${fmtTime(e.adjusted_start)} → ${fmtTime(e.adjusted_end)}
        ${e.clamped ? badge("clamped", "warning", "Started before 00:00:00,000; starts at zero, end kept") : ""}
        ${e.adjusted_end <= 0 ? badge("before zero", "danger") : ""}</td>
      <td class="small wrap">${e.text}</td></tr>`)}</tbody></table></div>`;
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
        <div class="stat"><span>Would extract</span><strong>${fmtInt(t.would_extract)}</strong></div>
        <div class="stat"><span>Skipped</span><strong>${fmtInt(t.skipped)}</strong></div>
        <div class="stat"><span>Cost</span><strong>No OpenAI calls</strong></div></div>`
    : html`<div class="stat-row">
        <div class="stat"><span>To translate</span><strong data-stat="eligible">${fmtInt(t.eligible)}</strong></div>
        <div class="stat"><span>Skipped</span><strong>${fmtInt(t.skipped)}</strong></div>
        ${coverageStats}
        <div class="stat"><span>Ambiguous</span><strong>${fmtInt(t.ambiguous)}</strong></div>
        <div class="stat"><span>Errors</span><strong>${fmtInt(t.errors)}</strong></div>
        <div class="stat"><span>Subtitle entries</span><strong>${fmtInt(t.entries)}</strong></div>
        <div class="stat"><span>Batches</span><strong>${fmtInt(t.batches)}</strong></div>
        <div class="stat"><span>Est. input tokens</span><strong>${fmtInt(t.est_input_tokens)}</strong></div>
        <div class="stat"><span>Est. output tokens</span><strong>${fmtInt(t.est_output_tokens)}</strong></div>
        <div class="stat stat-accent"><span>Estimated cost</span><strong>${fmtUSD(t.est_cost_usd)}</strong></div>
        <div class="stat"><span>Ceiling</span><strong>${plan.budget_usd ? fmtUSD(plan.budget_usd) : "none"}</strong></div>
      </div>`;
  return html`${stats}
    ${plan.settings ? html`<p class="muted small">Model <code>${plan.settings.model}</code> ·
      ${plan.settings.source_lang} → ${plan.settings.target_lang} · batch size ${plan.settings.batch_size}
      ${plan.pricing ? html` · $${plan.pricing.input}/$${plan.pricing.output} per 1M tokens (in/out)` : " · pricing unknown"}</p>` : ""}
    ${coverageDetails(plan)}
    ${blockers.map((b) => callout("danger", b))}
    ${warnings.map((w) => callout("warning", w))}
    ${notes.map((n) => callout("info", n))}
    ${planEntriesTable(plan)}
    <p class="muted small">Plan #${plan.id} · created ${fmtDate(plan.created_at)} · expires ${fmtDate(plan.expires_at)}.
      Plans are read-only previews; nothing has been changed yet.</p>`;
}

const VARIANT_TEXT = { sdh: "SDH", forced: "forced", commentary: "commentary" };

/** One line of coverage evidence (fields from engine/coverage.py ``evaluate_item``). */
export function evidenceText(ev) {
  const language = ev.language || "conflicting language metadata";
  const variant = VARIANT_TEXT[ev.variant] ? `, ${VARIANT_TEXT[ev.variant]}` : "";
  if (ev.kind === "external") return `External file ${ev.file}: ${language}${variant}`;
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
  provider_search: "OpenSubtitles search plan",
  provider_download: "OpenSubtitles download plan",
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
  const modal = openModal({
    title: PLAN_TITLE[plan.kind] || "Plan",
    wide: true,
    body: html`${planSummary(plan)}
      ${plan.executable ? html`<form class="confirm-form" data-confirm>
        ${override ? html`<label class="check override-ack">
          <input type="checkbox" name="override_ack" required>
          <span><strong>Retranslate anyway.</strong> I understand that this item already has
          target-language subtitles (${override.reason}) and that this paid translation is normally
          unnecessary. If those subtitles change before the job runs, it will not translate.</span></label>` : ""}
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
          <button type="submit" class="btn btn-primary">${icon("play")} Confirm and start</button>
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
        });
        modal.close();
        toast(result.created ? `Job #${result.job.id} started` : `Job #${result.job.id} was already started`, "success");
        if (onStarted) onStarted(result.job);
      } catch (error) {
        button.disabled = false;
        button.textContent = "Confirm and start";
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
