import { api } from "../api.js";
import {
  CATEGORY, CATEGORY_ORDER, PROVIDER_STATE, actionBadge, badge, callout, categoryBadge, confirmPlan,
  coverageBadge, decisionBadge, emptyState, errorBox, freshnessBadge, modelOptions, modelPriceHint,
  openModal, recommendationBadge, scopeText, toast, trackVariantBadges,
} from "../components.js";
import { $, $all, debounce, fmtDate, fmtInt, html, navigate, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { findSubtitlesDialog, historyDialog, providerBatchDialog, timingDialog } from "./subtitle_tools.js";

// Filters survive navigation to job and plan pages within the browser session.
const STORAGE_KEY = "library.filters";

function savedQuery() {
  try {
    return sessionStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function saveQuery(query) {
  try {
    sessionStorage.setItem(STORAGE_KEY, query);
  } catch {
    // Storage unavailable (private mode): the URL still carries the filters.
  }
}

// [URL/state key, API filter, label, hint]. Coverage filters use effective coverage
// (external subtitles and embedded tracks); "External" chips use the CLI categories.
const QUICK_FILTERS = [
  ["missing", "missing_ptbr", "Missing PT-BR", "No standard Brazilian Portuguese, external or embedded (inspected items only)"],
  ["ptbr_available", "ptbr_available", "PT-BR available", "Standard Brazilian Portuguese for every video, external or embedded"],
  ["ptbr_embedded", "ptbr_embedded", "Embedded PT-BR", "A standard Brazilian Portuguese track inside the video"],
  ["ptbr_external", "ptbr_external", "External PT-BR", "A standard .pt-BR subtitle file next to the video"],
  ["generic_pt", "generic_pt", "Generic PT", "Portuguese not confirmed as Brazilian (external or embedded)"],
  ["needs_review", "needs_review", "Needs review", "Generic, partial or SDH-only Portuguese, or conflicting metadata"],
  ["translatable", "translatable", "Ready to translate", "English source and nothing Portuguese"],
  ["extract_ptbr", "extract_ptbr", "PT-BR extractable", "Embedded Brazilian Portuguese text track without an external file"],
  ["extractable", "extractable", "English extractable", "Embedded English text track eligible for extraction"],
  ["discovery_incomplete", "discovery_incomplete", "Discovery incomplete", "Embedded subtitles not inspected yet, or inspection failed"],
  ["ambiguous", "ambiguous", "Ambiguous", "External subtitles match more than one video"],
  ["probe_error", "probe_error", "Probe errors", "Embedded subtitle inspection failed"],
  ["provider_match", "provider_match", "OpenSubtitles match", "A recommended OpenSubtitles PT-BR result is known (searched, not expired)"],
];

function stateFromParams(params, libraries, settings) {
  const lib = params.get("lib") || libraries[0]?.key;
  return {
    lib,
    q: params.get("q") || "",
    categories: params.getAll("cat"),
    ...Object.fromEntries(QUICK_FILTERS.map(([key]) => [key, params.get(key) === "1"])),
    show: params.get("show") || "",
    season: params.get("season") || "",
    sort: params.get("sort") || (libraries.find((l) => l.key === lib)?.kind === "tv" ? "episode" : "title"),
    order: params.get("order") || "asc",
    page: Number(params.get("page") || 1),
    page_size: settings?.preferences?.page_size || 50,
    selected: new Set(),
    allMatching: false,
  };
}

function quickFilterValues(state) {
  return Object.fromEntries(QUICK_FILTERS.map(([key, apiKey]) => [apiKey, state[key]]));
}

function apiFilters(state) {
  return {
    library: state.lib,
    q: state.q,
    category: state.categories,
    ...quickFilterValues(state),
    show: state.show || undefined,
    season: state.season || undefined,
  };
}

function filterBody(state) {
  return {
    q: state.q || null,
    categories: state.categories.length ? state.categories : null,
    ...quickFilterValues(state),
    show: state.show || null,
    season: state.season || null,
  };
}

function syncUrl(state) {
  const q = new URLSearchParams();
  q.set("lib", state.lib);
  if (state.q) q.set("q", state.q);
  state.categories.forEach((c) => q.append("cat", c));
  for (const [key] of QUICK_FILTERS) if (state[key]) q.set(key, "1");
  if (state.show) q.set("show", state.show);
  if (state.season) q.set("season", state.season);
  q.set("sort", state.sort);
  if (state.order !== "asc") q.set("order", state.order);
  if (state.page > 1) q.set("page", state.page);
  history.replaceState(null, "", `#/library?${q}`);
  saveQuery(q.toString());
}

function seasonName(key) {
  if (key === "unknown") return "Unknown season";
  if (key === "0") return "Specials";
  return `Season ${key}`;
}

function itemName(item) {
  if (item.kind === "episode") {
    return html`<div class="cell-title">${item.episode_code ? html`<span class="ep">${item.episode_code}</span>` : ""}
      ${item.display_name}</div><div class="muted small">${item.show_name} · ${item.season === null ? "Unknown season" : item.season === 0 ? "Specials" : `Season ${item.season}`}</div>`;
  }
  return html`<div class="cell-title">${item.title}</div>
    <div class="muted small truncate" title="${item.rel_path}">${item.display_name}</div>`;
}

function embeddedLanguages(item) {
  if (item.embedded_count === null) return html`<span class="muted" title="Run Discover embedded">not inspected</span>`;
  if (!item.embedded_count) return html`<span class="muted">none</span>`;
  return html`${item.embedded_languages.map((l) => html`<code class="tag ${l === "pt-BR" ? "tag-strong" : ""}">${l}</code>`)}
    <span class="muted"> · ${fmtInt(item.embedded_count)} track${item.embedded_count === 1 ? "" : "s"}</span>`;
}

function rows(items, state) {
  return items.map((item) => html`<tr data-id="${item.id}" class="${state.selected.has(item.id) ? "selected" : ""}">
    <td class="col-check"><input type="checkbox" data-select="${item.id}" aria-label="Select ${item.display_name}"
      ${state.selected.has(item.id) || state.allMatching ? "checked" : ""} ${state.allMatching ? "disabled" : ""}></td>
    <td><button class="link-button" data-open="${item.id}">${itemName(item)}</button></td>
    <td data-label="Coverage" data-coverage="${item.coverage_status || ""}">${coverageBadge(item.coverage_status, item.coverage_reason)}
      <div class="muted small reason">${item.coverage_reason || ""}</div></td>
    <td class="small" data-label="External">${categoryBadge(item.category)}
      <div>${item.external_tags.length ? item.external_tags.map((t) => html`<code class="tag">${t}</code>`) : ""}</div></td>
    <td class="small" data-label="Embedded">${embeddedLanguages(item)}
      ${item.probe_status === "error" ? badge("probe error", "danger") : ""}</td>
    <td data-label="Recommended" data-recommendation="${item.recommendation?.code || ""}">${recommendationBadge(item.recommendation, { short: true })}
      ${item.recommendation?.code === "none" ? "" : html`<div class="small muted">${actionBadge(item.coverage_action)}</div>`}</td>
    <td data-label="Translation">${decisionBadge(item.translate_status)}</td>
  </tr>`);
}

function exportHref(state, fmt) {
  const q = new URLSearchParams({ library: state.lib, format: fmt });
  const f = apiFilters(state);
  if (f.q) q.set("q", f.q);
  f.category.forEach((c) => q.append("category", c));
  for (const [, key] of QUICK_FILTERS) if (f[key]) q.set(key, "true");
  if (f.show) q.set("show", f.show);
  if (f.season) q.set("season", f.season);
  return `/api/library/export?${q}`;
}

const LANGUAGE_LABEL = { "pt-BR": "PT-BR", "pt-PT": "European PT", pt: "Generic PT", en: "English", other: "Other" };

function normalizedLanguage(t) {
  const n = t.normalized;
  if (!n) return html`<span class="muted">—</span>`;
  if (n.conflict) return html`${badge("Conflict", "danger", n.conflict)}`;
  const label = LANGUAGE_LABEL[n.language] || (n.language ? n.language : "unknown");
  const tone = n.language === "pt-BR" ? "success" : n.language === "pt" || n.language === "pt-PT" ? "teal" : n.language === "en" ? "info" : "muted";
  return html`${badge(label, tone, `From the ${n.language_basis || "metadata"}${n.refined_by_title ? " (title refines the tag)" : ""}`)}`;
}

function dispositionText(t) {
  if (!t.disposition) return html`<span class="muted small" title="Probed before dispositions were recorded; refresh discovery">not recorded</span>`;
  const set = Object.entries(t.disposition).filter(([, v]) => v).map(([k]) => k);
  return html`<span class="small">${set.length ? set.join(", ") : "none"}</span>`;
}

function englishCell(t) {
  if (t.eligible) {
    return html`${t.selected ? badge("selected", "success", "CLI default choice") : badge("eligible", "info")}
      <button class="btn btn-xs" data-extract-track="${t.subtitle_stream_index}" data-video="${t.video_file}">Extract EN</button>`;
  }
  if (t.normalized && t.normalized.language === "en") return html`<span class="muted small">${t.ineligible_reason || "not eligible"}</span>`;
  return "";
}

function ptbrCell(t) {
  if (!t.ptbr_eligible) return "";
  return html`${t.ptbr_selected ? badge("default", "success", "Chosen when extracting PT-BR without picking a track") : ""}
    <button class="btn btn-xs" data-extract-ptbr-track="${t.subtitle_stream_index}" data-video="${t.video_file}">Extract PT-BR</button>`;
}

function trackTable(item) {
  if (item.embedded === null) {
    return html`<p class="muted">Embedded tracks have not been inspected yet. Run <strong>Discover embedded</strong>.</p>`;
  }
  if (!item.embedded.length) return html`<p class="muted">No embedded subtitle streams.</p>`;
  return html`<div class="table-wrap"><table class="table compact track-table">
    <thead><tr><th>Video</th><th>Stream</th><th>Raw tag</th><th>Title</th><th>Codec</th><th>Dispositions</th>
      <th>Normalized</th><th>Type</th><th>Extraction</th></tr></thead>
    <tbody>${item.embedded.map((t) => html`<tr data-stream="${t.stream_index}">
      <td class="small"><span class="truncate" title="${t.video_file}">${t.video_file}</span></td>
      <td>#${t.stream_index}<div class="muted small">sub ${t.subtitle_stream_index}</div></td>
      <td>${t.raw_language_tag ? html`<code>${t.raw_language_tag}</code>` : html`<span class="muted">none</span>`}</td>
      <td class="small wrap">${t.title || "—"}</td>
      <td><code>${t.codec || "?"}</code> ${badge(t.codec_kind, t.codec_kind === "text" ? "info" : t.codec_kind === "image" ? "warning" : "muted",
        t.codec_kind === "image" ? "Plays in the video player; cannot be extracted to SRT without OCR" : "")}</td>
      <td>${dispositionText(t)}</td>
      <td data-normalized>${normalizedLanguage(t)}</td>
      <td>${t.normalized && t.normalized.variant !== "standard" ? trackVariantBadges(t.normalized) : html`<span class="small">standard</span>`}</td>
      <td class="track-actions">${englishCell(t)}${ptbrCell(t)}</td>
    </tr>`)}</tbody></table></div>`;
}

const ACTION_HINT = {
  none: "Subtitles are available; no translation is needed.",
  extract_pt_br: "Optional: write the embedded PT-BR track as an external .pt-BR.srt (no OpenAI calls).",
  extract_en: "Extract the embedded English track first; translation then uses the extracted file.",
  translate: "An English source exists and no Portuguese subtitle was found.",
  review: "Check the existing Portuguese subtitles before deciding to translate.",
  discover: "Run Discover embedded so existing embedded subtitles are known.",
  refresh: "Embedded discovery failed; refresh it before deciding.",
};

function coverageSection(item) {
  const c = item.coverage;
  if (!c) return "";
  const videos = c.videos || [];
  return html`<section class="coverage-summary" data-item-coverage>
    <dl class="kv">
      <dt>Effective PT-BR</dt><dd>${coverageBadge(c.status, c.reason)} ${c.reason}</dd>
      <dt>Next action</dt><dd>${actionBadge(c.action)} <span class="muted small">${ACTION_HINT[c.action] || ""}</span></dd>
      <dt>Sources</dt><dd class="small">External PT-BR: ${c.pt_br_external ? "yes" : "no"} · Embedded PT-BR: ${c.pt_br_embedded ? "yes" : "no"}
        · Generic PT: ${c.generic_pt ? "yes" : "no"} · English: ${c.en_external ? "external" : c.en_embedded ? "embedded only" : "none"}</dd>
      ${videos.length > 1 ? html`<dt>Per video</dt><dd>${videos.map((v) => html`<div class="small"><code>${v.video}</code>:
        ${v.pt_br ? badge("PT-BR", "success") : badge("no PT-BR", "muted")} ${v.probe !== "ok" ? badge(v.probe === "error" ? "probe failed" : "not inspected", "orange") : ""}</div>`)}</dd>` : ""}
    </dl>
    ${(c.notes || []).map((n) => html`<p class="muted small">${n}</p>`)}
  </section>`;
}

function detailBody(item) {
  const ptbrTracks = (item.embedded || []).filter((t) => t.ptbr_eligible);
  const defaultPtbr = ptbrTracks.some((t) => t.ptbr_selected);
  const blocked = item.coverage && item.coverage.status && item.translate_status === "SKIP" && item.coverage.action !== "translate";
  return html`<div class="detail">
    <div class="detail-head">${coverageBadge(item.coverage_status, item.coverage_reason)}
      <span class="muted small">External: ${categoryBadge(item.category)}</span>
      <span class="muted small">Updated ${fmtDate(item.updated_at)}</span></div>
    ${coverageSection(item)}
    ${item.recommendation ? html`<section class="recommendation" data-item-recommendation>
      <p><strong>Recommended:</strong> ${recommendationBadge(item.recommendation)} <span class="small">${item.recommendation.detail}</span></p>
      <p class="muted small">${PROVIDER_STATE[item.recommendation.provider] || ""}. Recommendations are advisory: nothing runs
        until you review and confirm a plan.</p></section>` : ""}
    <dl class="kv">
      <dt>Folder</dt><dd><code>${item.rel_dir || "(library root)"}</code></dd>
      <dt>Video files</dt><dd>${item.video_files.map((v) => html`<code class="block">${v}</code>`)}</dd>
      ${item.kind === "episode" ? html`<dt>Episode</dt><dd>${item.show_name} · ${item.season_label || ""} · ${item.episode_code || "no episode code"}</dd>` : ""}
      <dt>Translation</dt><dd>${decisionBadge(item.translate_status)} ${item.translate_reason}</dd>
      <dt>Extraction</dt><dd>${decisionBadge(item.extract_status)} ${item.extract_reason}</dd>
    </dl>
    ${item.ambiguous.length ? callout("danger", html`<strong>Ambiguous association.</strong> ${item.ambiguous.join("; ")}`) : ""}
    ${item.probe_error ? callout("warning", html`<strong>Probe error:</strong> ${item.probe_error}`) : ""}
    <h3 class="subhead">External subtitles</h3>
    ${item.external.length ? html`<div class="table-wrap"><table class="table compact">
      <thead><tr><th>File</th><th>Language</th><th>Attributes</th><th>Classification</th><th></th></tr></thead>
      <tbody>${item.external.map((s) => html`<tr>
        <td class="small wrap"><code>${s.filename}</code></td>
        <td>${s.language_tag || html`<span class="muted">unlabeled</span>`}</td>
        <td>${s.attributes.length ? s.attributes.map((a) => badge(a, "warning")) : "—"}</td>
        <td class="small">${s.is_brazilian_portuguese ? "PT-BR" : s.is_generic_portuguese ? "Generic PT" : s.is_english ? "English" : s.is_unlabeled ? "Unlabeled" : "Other"}
          ${s.is_specialized_variant ? html` <span class="muted">(specialized, not full coverage)</span>` : ""}</td>
        <td class="actions-cell"><button class="btn btn-xs" data-translate-file="${s.filename}">Translate…</button>
          ${s.filename.toLowerCase().endsWith(".srt") ? html`<button class="btn btn-xs" data-timing-file="${s.filename}" title="Shift every timestamp by a constant offset (preview first)">${icon("clock", { size: 14 })} Adjust timing…</button>` : ""}</td>
      </tr>`)}</tbody></table></div>` : html`<p class="muted">No external subtitles are associated with this video.</p>`}
    ${item.backups ? html`<p class="small"><button class="link-button link-inline" data-history>${fmtInt(item.backups)} backup(s) and timing history…</button></p>` : ""}
    <h3 class="subhead">Embedded subtitles</h3>
    ${trackTable(item)}
    ${blocked && item.coverage.blocker ? callout("info", html`Translation is not offered: ${item.coverage.blocker.reason}.
      To retranslate anyway, use <strong>Translate…</strong> on an English subtitle and confirm the override explicitly.`) : ""}
    <div class="form-actions">
      <button class="btn" data-find-subtitles title="Search OpenSubtitles (free) and choose a subtitle to download">${icon("search")} Find subtitles…</button>
      <button class="btn" data-plan-extract-ptbr ${defaultPtbr ? "" : "disabled"}
        title="${defaultPtbr ? "Write the embedded Brazilian Portuguese track as a .pt-BR.srt file (no OpenAI calls)" : "No standard embedded PT-BR text track to extract by default; pick a track above"}">${icon("extract")} Extract PT-BR</button>
      <button class="btn" data-plan-extract ${item.extract_status === "ELIGIBLE" ? "" : "disabled"}>${icon("extract")} Extract English</button>
      <button class="btn btn-primary" data-plan-translate ${item.translate_status === "TRANSLATE" ? "" : "disabled"}
        title="${item.translate_status === "TRANSLATE" ? "" : item.translate_reason}">${icon("translate")} Plan translation</button>
    </div></div>`;
}

export function batchTranslateDialog({ library, selection, settings, onStarted }) {
  const d = settings.defaults;
  const modal = openModal({
    title: "Plan batch translation",
    body: html`<form class="form-grid" data-batch>
      <p class="muted span-2">${selection.label}. The plan is a read-only preview: eligibility, skip reasons,
        output names and cost are computed now and must be confirmed before anything runs.</p>
      <div class="field"><label for="b-model">Model</label><select id="b-model" name="model" data-model-select>
        ${modelOptions(settings.models, d.model)}</select>
        ${modelPriceHint(settings.models, d.model)}</div>
      <div class="field"><label for="b-size">Batch size</label>
        <input id="b-size" name="batch_size" type="number" min="1" max="${settings.max_batch_size}" value="${d.batch_size}" required></div>
      <div class="field"><label for="b-budget">Estimated spending ceiling (USD)</label>
        <input id="b-budget" name="budget" type="number" min="0.01" step="0.01" value="${d.budget_usd ?? ""}" placeholder="No ceiling">
        <small class="muted">Local estimate checked before each file and batch; not an OpenAI billing cap.</small></div>
      <div class="field"><label>Languages</label><div class="static">English → Brazilian Portuguese (pt-BR)</div>
        <small class="muted">Library batches follow the CLI scanner, which recognizes English sources and Portuguese targets.</small></div>
      <p class="muted small span-2">Items that already have Brazilian Portuguese subtitles (external files or
        embedded tracks), only generic/SDH Portuguese, conflicting metadata, or uninspected embedded
        subtitles are excluded automatically, with the reason shown in the plan. Batches have no override.</p>
      <label class="check span-2"><input type="checkbox" name="include_variants">
        <span>Include forced/SDH/HI/CC English variants as sources (CLI <code>--include-variants</code>)</span></label>
      <div class="form-actions span-2"><button type="button" class="btn btn-ghost" data-close>Cancel</button>
        <button class="btn btn-primary" type="submit">Preview plan</button></div>
    </form>`,
  });
  const form = $("[data-batch]", modal.content);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const button = $("button[type=submit]", form);
    button.disabled = true;
    button.textContent = "Building plan…";
    try {
      const plan = await api.post("/api/plans/batch-translation", {
        library,
        ...selection.body,
        model: form.model.value,
        batch_size: Number(form.batch_size.value),
        include_variants: form.include_variants.checked,
        budget_usd: form.budget.value ? Number(form.budget.value) : null,
      });
      modal.close();
      confirmPlan(plan, { onStarted });
    } catch (error) {
      button.disabled = false;
      button.textContent = "Preview plan";
      toast(error.message, "danger");
    }
  });
}

export async function planExtraction(library, body, onStarted) {
  try {
    toast(`Building ${body.language === "pt-BR" ? "PT-BR" : "English"} extraction plan (probing changed videos)…`);
    const plan = await api.post("/api/plans/extraction", { library, ...body });
    confirmPlan(plan, { onStarted });
  } catch (error) {
    toast(error.message, "danger");
  }
}

export async function libraryView(root, params, ctx) {
  const [libraries, settings] = await Promise.all([api.get("/api/libraries"), ctx.settings()]);
  if (!libraries.length) {
    setHTML(root, emptyState("No libraries configured", "Set ST_MOVIES_ROOT / ST_TV_ROOT on the server."));
    return () => {};
  }
  // Coming back to the library (from a job or plan) restores the last filters.
  if (![...params.keys()].length) {
    const saved = savedQuery();
    if (saved) {
      const restored = new URLSearchParams(saved);
      if (libraries.some((l) => l.key === restored.get("lib"))) params = restored;
    }
  }
  const state = stateFromParams(params, libraries, settings);
  let shows = [];
  let seasons = [];
  // id → item_key of every listed item: ids can be reused after a rescan, so
  // selections carry the item key and the server verifies each pair.
  const keyOf = new Map();
  const keysFor = (ids) => Object.fromEntries(ids.map((id) => [id, keyOf.get(id) || ""]));
  let listing = null;
  let controller = null;
  const library = () => libraries.find((l) => l.key === state.lib) || libraries[0];

  setHTML(root, html`<div class="page-header"><div><h1>Library</h1>
      <p class="muted">External and embedded subtitle inventory. PT-BR coverage counts external files and
        embedded tracks; analysis is read-only.</p></div>
      <div class="actions">
        <button class="btn" data-scan="library">${icon("refresh")} Scan</button>
        <button class="btn" data-scan="coverage">${icon("search")} Discover embedded</button>
        <div class="menu"><a class="btn btn-ghost" data-export="json" download>${icon("download")} JSON</a>
          <a class="btn btn-ghost" data-export="csv" download>${icon("download")} CSV</a></div>
      </div></div>
    <nav class="tabs" role="tablist">${libraries.map((l) => html`<button role="tab" class="tab" data-lib="${l.key}"
      aria-selected="${String(l.key === state.lib)}">${icon(l.kind === "tv" ? "tv" : "film")} ${l.label}
      <span class="count">${fmtInt(l.items)}</span></button>`)}</nav>
    <div data-banner></div>
    <div class="toolbar card">
      <div class="search">${icon("search")}<input type="search" placeholder="Search title, file or folder" aria-label="Search"
        value="${state.q}" data-search></div>
      <select data-sort aria-label="Sort">
        ${[["title", "Title"], ["episode", "Show / episode"], ["name", "File name"], ["category", "Coverage"], ["path", "Folder"], ["updated", "Recently updated"]]
          .map(([v, l]) => html`<option value="${v}" ${state.sort === v ? "selected" : ""}>${l}</option>`)}
      </select>
      <button class="btn btn-ghost btn-icon" data-order aria-label="Toggle sort order" title="Toggle sort order">${state.order === "asc" ? "↑" : "↓"}</button>
      <select data-show aria-label="Show" ${library().kind === "tv" ? "" : "hidden"}><option value="">All shows</option></select>
      <select data-season aria-label="Season" ${library().kind === "tv" ? "" : "hidden"}><option value="">All seasons</option></select>
      <div class="chips" role="group" aria-label="Quick filters">${QUICK_FILTERS.map(([k, , l, hint]) => html`<button class="chip"
        data-quick="${k}" title="${hint}" aria-pressed="${String(state[k])}">${l}</button>`)}</div>
      <div class="chips" role="group" aria-label="External subtitle category filter"><span class="muted small chip-label">External files:</span>
        ${CATEGORY_ORDER.map((c) => html`<button class="chip tone-${CATEGORY[c].tone}"
        data-cat="${c}" title="${CATEGORY[c].hint}" aria-pressed="${String(state.categories.includes(c))}">${CATEGORY[c].label}</button>`)}</div>
    </div>
    <div class="selection-bar" data-selection hidden></div>
    <div class="card table-card"><div data-table aria-live="polite"></div></div>
    <div class="pagination" data-pages></div>`);

  const banner = $("[data-banner]", root);
  const table = $("[data-table]", root);
  const pages = $("[data-pages]", root);
  const selectionBar = $("[data-selection]", root);

  const renderBanner = () => {
    const lib = library();
    const notes = [];
    if (lib.freshness === "unavailable") notes.push(callout("info", "This library has not been scanned yet. Run a scan to build the inventory."));
    if (lib.freshness === "stale") notes.push(callout("warning", html`Showing the last valid inventory
      (${lib.last_successful_scan ? fmtDate(lib.last_successful_scan.finished_at) : "unknown"}). It may be out of date
      because the last scan failed or the NAS is unavailable.`));
    if (lib.freshness === "partial") notes.push(callout("warning", html`The last scan completed with
      ${lib.last_successful_scan.errors.length} problem(s); some folders may be missing.`));
    setHTML(banner, html`<div class="banner-row"><span>${freshnessBadge(lib)}</span>
      <span class="muted small">${lib.last_successful_scan ? `${fmtInt(lib.last_successful_scan.items)} items · ${fmtInt(lib.last_successful_scan.directories)} folders` : ""}</span></div>${notes}`);
    for (const a of $all("[data-export]", root)) a.href = exportHref(state, a.dataset.export);
  };

  const filtersActive = () => Boolean(state.q || state.categories.length || QUICK_FILTERS.some(([k]) => state[k]));
  const seasonInfo = () => seasons.find((s) => s.key === state.season);
  // "season" = the whole show/season regardless of other filters.
  const scopeKind = () => (state.wholeSeason ? "season" : state.allMatching ? "all_matching" : "selection");

  const renderSelection = () => {
    const season = seasonInfo();
    const count = state.wholeSeason ? season?.episodes || 0 : state.allMatching ? listing?.total || 0 : state.selected.size;
    selectionBar.hidden = count === 0 && !(listing && listing.total);
    const where = [state.show, state.season ? seasonName(state.season) : ""].filter(Boolean).join(" · ");
    const what = state.wholeSeason ? "in the entire season" : state.allMatching
      ? (filtersActive() || where ? "matching the filters" : "in the entire library")
      : "selected";
    setHTML(selectionBar, html`<span data-scope-summary><strong>${fmtInt(count)}</strong> ${count === 1 ? "item" : "items"} ${what}${where ? html` · <strong>${where}</strong>` : ""}</span>
      ${listing && listing.total ? html`<button class="btn btn-xs btn-ghost" data-select-all>${state.allMatching ? "Select individual items" : `Select all ${fmtInt(listing.total)} matching`}</button>` : ""}
      ${state.show && state.season && season ? html`<button class="btn btn-xs btn-ghost" data-whole-season aria-pressed="${String(state.wholeSeason)}"
        title="Every episode of this season, ignoring the other filters">${state.wholeSeason ? "Use filters again" : `Entire ${seasonName(state.season)} (${fmtInt(season.episodes)})`}</button>` : ""}
      ${count ? html`<button class="btn btn-xs btn-ghost" data-clear>Clear</button>
        <span class="spacer"></span>
        <button class="btn btn-sm" data-bulk-find title="Search OpenSubtitles (no downloads, no allowance used)">${icon("search")} Find subtitles</button>
        <button class="btn btn-sm" data-bulk-download title="Plan downloads from stored search results (uses allowance after confirmation)">${icon("download")} Download subtitles</button>
        <button class="btn btn-sm" data-bulk-discover title="Inspect embedded subtitles of this scope only">${icon("search")} Discover embedded</button>
        <button class="btn btn-sm" data-bulk-extract-ptbr title="Extract embedded Brazilian Portuguese tracks (no OpenAI calls)">${icon("extract")} Extract PT-BR</button>
        <button class="btn btn-sm" data-bulk-extract>${icon("extract")} Extract English</button>
        <button class="btn btn-sm btn-primary" data-bulk-translate>${icon("translate")} Plan translation</button>` : ""}`);
  };

  // Any filter change invalidates the selection: ids chosen under other filters
  // must never be carried into a batch operation unnoticed.
  const resetSelection = () => {
    state.selected.clear();
    state.allMatching = false;
    state.wholeSeason = false;
  };

  const load = async () => {
    syncUrl(state);
    renderBanner();
    if (controller) controller.abort();
    controller = new AbortController();
    setHTML(table, html`<div class="loading">Loading…</div>`);
    try {
      listing = await api.get("/api/library/items", {
        ...apiFilters(state), sort: state.sort, order: state.order, page: state.page, page_size: state.page_size,
      }, controller.signal);
    } catch (error) {
      if (error.name === "AbortError") return;
      setHTML(table, errorBox(error.message));
      return;
    }
    for (const it of listing.items) keyOf.set(it.id, it.item_key);
    if (!listing.items.length) {
      setHTML(table, emptyState("Nothing matches", library().items ? "Adjust the filters or search." : "Scan the library to populate the inventory."));
    } else {
      setHTML(table, html`<div class="table-wrap"><table class="table stack">
        <thead><tr><th class="col-check"><input type="checkbox" data-select-page aria-label="Select page"></th>
          <th>${library().kind === "tv" ? "Episode" : "Movie"}</th><th>PT-BR coverage</th><th>External</th><th>Embedded</th>
          <th>Recommended</th><th>Translation</th></tr></thead>
        <tbody>${rows(listing.items, state)}</tbody></table></div>`);
    }
    setHTML(pages, listing.pages > 1 ? html`<button class="btn btn-sm" data-page="${state.page - 1}" ${state.page <= 1 ? "disabled" : ""}>Previous</button>
      <span class="muted">Page ${state.page} of ${listing.pages} · ${fmtInt(listing.total)} items</span>
      <button class="btn btn-sm" data-page="${state.page + 1}" ${state.page >= listing.pages ? "disabled" : ""}>Next</button>`
      : html`<span class="muted">${fmtInt(listing.total)} items</span>`);
    renderSelection();
  };

  const loadShows = async () => {
    const select = $("[data-show]", root);
    if (library().kind !== "tv") {
      select.hidden = true;
      return;
    }
    shows = await api.get("/api/library/shows", { library: state.lib });
    if (state.show && !shows.some((s) => s.show_name === state.show)) state.show = "";
    select.hidden = false;
    setHTML(select, html`<option value="">All shows</option>${shows.map((s) => html`<option value="${s.show_name}"
      ${s.show_name === state.show ? "selected" : ""}>${s.show_name} (${s.episodes})</option>`)}`);
  };

  // Season options come from the inventory of the selected show (or of all shows).
  const loadSeasons = async () => {
    const select = $("[data-season]", root);
    if (library().kind !== "tv") {
      select.hidden = true;
      state.season = "";
      return;
    }
    seasons = await api.get("/api/library/seasons", { library: state.lib, show: state.show || undefined });
    if (state.season && !seasons.some((s) => s.key === state.season)) state.season = "";
    select.hidden = false;
    setHTML(select, html`<option value="">All seasons</option>${seasons.map((s) => html`<option value="${s.key}"
      ${s.key === state.season ? "selected" : ""}>${s.label} (${s.episodes})</option>`)}`);
  };

  const selectionPayload = () => {
    const scope = {
      kind: scopeKind(),
      show: state.show || null,
      season: state.season || null,
    };
    if (state.wholeSeason) {
      const count = seasonInfo()?.episodes ?? null;
      const label = scopeText({ ...scope, count, season_label: seasonName(state.season) });
      return { label, body: { scope: { ...scope, count } } };
    }
    if (state.allMatching) {
      const count = listing.total;
      const label = scopeText({ ...scope, kind: filtersActive() || scope.show || scope.season ? "all_matching" : "library", count,
        season_label: state.season ? seasonName(state.season) : null });
      return { label, body: { all_matching: filterBody(state), scope: { ...scope, count } } };
    }
    const count = state.selected.size;
    const label = scopeText({ ...scope, count, season_label: state.season ? seasonName(state.season) : null });
    const ids = [...state.selected];
    return { label, body: { item_ids: ids, item_keys: keysFor(ids), scope: { ...scope, count } } };
  };

  const started = (job) => navigate(`/jobs/${job.id}`);

  const openDetail = async (id) => {
    let item;
    try {
      item = await api.get(`/api/library/items/${id}`);
    } catch (error) {
      toast(error.message, "danger");
      return;
    }
    const one = { [item.id]: item.item_key };
    const modal = openModal({ title: item.kind === "episode" ? `${item.show_name} · ${item.display_name}` : item.title, wide: true, body: detailBody(item) });
    on(modal.content, "click", "[data-translate-file]", (_ev, el) => {
      modal.close();
      navigate(`/translate?lib=${encodeURIComponent(item.library)}&item=${item.id}&file=${encodeURIComponent(el.dataset.translateFile)}`);
    });
    on(modal.content, "click", "[data-extract-track]", (_ev, el) => {
      modal.close();
      planExtraction(item.library, {
        item_ids: [item.id],
        item_keys: one,
        track_overrides: { [String(item.id)]: { [el.dataset.video]: Number(el.dataset.extractTrack) } },
      }, started);
    });
    on(modal.content, "click", "[data-extract-ptbr-track]", (_ev, el) => {
      modal.close();
      planExtraction(item.library, {
        item_ids: [item.id],
        item_keys: one,
        language: "pt-BR",
        track_overrides: { [String(item.id)]: { [el.dataset.video]: Number(el.dataset.extractPtbrTrack) } },
      }, started);
    });
    on(modal.content, "click", "[data-plan-extract]", () => {
      modal.close();
      planExtraction(item.library, { item_ids: [item.id], item_keys: one }, started);
    });
    on(modal.content, "click", "[data-plan-extract-ptbr]", () => {
      modal.close();
      planExtraction(item.library, { item_ids: [item.id], item_keys: one, language: "pt-BR" }, started);
    });
    on(modal.content, "click", "[data-plan-translate]", () => {
      modal.close();
      batchTranslateDialog({ library: item.library, selection: { label: "1 item", body: { item_ids: [item.id], item_keys: one } }, settings, onStarted: started });
    });
    on(modal.content, "click", "[data-find-subtitles]", () => {
      modal.close();
      findSubtitlesDialog(item, { onStarted: started });
    });
    on(modal.content, "click", "[data-timing-file]", (_ev, el) => {
      modal.close();
      timingDialog(item, el.dataset.timingFile, { onStarted: started });
    });
    on(modal.content, "click", "[data-history]", () => {
      modal.close();
      historyDialog(item, { onStarted: started });
    });
  };

  const reload = debounce(() => {
    state.page = 1;
    load();
  }, 300);

  const offs = [
    on(root, "input", "[data-search]", (_ev, el) => {
      state.q = el.value.trim();
      resetSelection();
      reload();
    }),
    on(root, "change", "[data-sort]", (_ev, el) => {
      state.sort = el.value;
      load();
    }),
    on(root, "change", "[data-show]", async (_ev, el) => {
      state.show = el.value;
      state.page = 1;
      resetSelection();
      await loadSeasons().catch(() => {});
      load();
    }),
    on(root, "change", "[data-season]", (_ev, el) => {
      state.season = el.value;
      state.page = 1;
      resetSelection();
      load();
    }),
    on(root, "click", "[data-order]", (_ev, el) => {
      state.order = state.order === "asc" ? "desc" : "asc";
      el.textContent = state.order === "asc" ? "↑" : "↓";
      load();
    }),
    on(root, "click", "[data-cat]", (_ev, el) => {
      const c = el.dataset.cat;
      state.categories = state.categories.includes(c) ? state.categories.filter((x) => x !== c) : [...state.categories, c];
      el.setAttribute("aria-pressed", state.categories.includes(c));
      state.page = 1;
      resetSelection();
      load();
    }),
    on(root, "click", "[data-quick]", (_ev, el) => {
      const key = el.dataset.quick;
      state[key] = !state[key];
      el.setAttribute("aria-pressed", state[key]);
      state.page = 1;
      resetSelection();
      load();
    }),
    on(root, "click", "[data-lib]", (_ev, el) => {
      navigate(`/library?lib=${el.dataset.lib}`);
    }),
    on(root, "click", "[data-page]", (_ev, el) => {
      state.page = Number(el.dataset.page);
      load();
      root.scrollIntoView({ behavior: "smooth", block: "start" });
    }),
    on(root, "change", "[data-select]", (_ev, el) => {
      const id = Number(el.dataset.select);
      if (el.checked) state.selected.add(id);
      else state.selected.delete(id);
      el.closest("tr").classList.toggle("selected", el.checked);
      renderSelection();
    }),
    on(root, "change", "[data-select-page]", (_ev, el) => {
      for (const item of listing.items) {
        if (el.checked) state.selected.add(item.id);
        else state.selected.delete(item.id);
      }
      for (const box of $all("[data-select]", table)) {
        box.checked = el.checked;
        box.closest("tr").classList.toggle("selected", el.checked);
      }
      renderSelection();
    }),
    on(root, "click", "[data-select-all]", () => {
      state.allMatching = !state.allMatching;
      state.wholeSeason = false;
      load();
    }),
    on(root, "click", "[data-whole-season]", () => {
      state.wholeSeason = !state.wholeSeason;
      state.allMatching = false;
      state.selected.clear();
      load();
    }),
    on(root, "click", "[data-clear]", () => {
      resetSelection();
      load();
    }),
    on(root, "click", "[data-open]", (_ev, el) => openDetail(Number(el.dataset.open))),
    on(root, "click", "[data-bulk-translate]", () => {
      batchTranslateDialog({ library: state.lib, selection: selectionPayload(), settings, onStarted: started });
    }),
    on(root, "click", "[data-bulk-extract]", () => {
      planExtraction(state.lib, selectionPayload().body, started);
    }),
    on(root, "click", "[data-bulk-extract-ptbr]", () => {
      planExtraction(state.lib, { ...selectionPayload().body, language: "pt-BR" }, started);
    }),
    on(root, "click", "[data-bulk-find]", () => {
      providerBatchDialog({ library: state.lib, selection: selectionPayload(), mode: "search", onStarted: started });
    }),
    on(root, "click", "[data-bulk-download]", () => {
      providerBatchDialog({ library: state.lib, selection: selectionPayload(), mode: "download", onStarted: started });
    }),
    on(root, "click", "[data-bulk-discover]", async (_ev, el) => {
      const selection = selectionPayload();
      if (!confirm(`Inspect embedded subtitles for: ${selection.label}? This reads the videos (read-only).`)) return;
      el.disabled = true;
      try {
        const body = { kind: "coverage", libraries: [state.lib], scope: selection.body.scope };
        if (selection.body.item_ids) {
          body.item_ids = selection.body.item_ids;
          body.item_keys = selection.body.item_keys;
        }
        if (selection.body.all_matching) body.all_matching = selection.body.all_matching;
        const result = await api.post("/api/scans", body);
        toast(result.created ? `Discovery job #${result.job_id} queued` : `A scan is already running (job #${result.job_id})`, "success");
        navigate(`/jobs/${result.job_id}`);
      } catch (error) {
        toast(error.message, "danger");
      } finally {
        el.disabled = false;
      }
    }),
    on(root, "click", "[data-scan]", async (_ev, el) => {
      el.disabled = true;
      try {
        const result = await api.post("/api/scans", { libraries: [state.lib], kind: el.dataset.scan });
        toast(result.created ? `Scan job #${result.job_id} queued` : `A scan is already running (job #${result.job_id})`, "success");
        navigate(`/jobs/${result.job_id}`);
      } catch (error) {
        toast(error.message, "danger");
      } finally {
        el.disabled = false;
      }
    }),
  ];

  await loadShows().catch(() => {});
  await loadSeasons().catch(() => {});
  await load();
  return () => {
    if (controller) controller.abort();
    offs.forEach((off) => off());
  };
}
