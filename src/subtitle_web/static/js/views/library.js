import { api } from "../api.js";
import {
  CATEGORY, CATEGORY_ORDER, COVERAGE, PROVIDER_STATE, actionBadge, badge, pageToken, bindTabs, callout, categoryBadge, confirmDialog,
  confirmPlan, coverageBadge, decisionBadge, emptyState, errorBox, evidenceText, freshnessBadge, menuButton, modelOptions,
  modelPriceHint, openModal, pageHeader, pager, recommendationBadge, scopeText, selectTab, skeletonRows, tabList, tabPanel,
  toast, trackVariantBadges,
} from "../components.js";
import { $, $all, debounce, fmtDate, fmtInt, html, navigate, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { readPref, writePref } from "../theme.js";
import { autoSyncBatchDialog, autoSyncDialog } from "./auto_sync.js";
import { mountFindSubtitles, mountHistory, providerBatchDialog, timingDialog } from "./subtitle_tools.js";

// Filters survive navigation to job and plan pages within the browser session.
const STORAGE_KEY = "library.filters";
const PANEL_PREF = "st-library-filters";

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

// [URL/state key, API filter, label, hint, group]. Coverage filters use effective
// coverage (external subtitles and embedded tracks); "External files" use CLI categories.
// "primary" filters are always visible; the others live in the Filters panel.
const QUICK_FILTERS = [
  ["missing", "missing_ptbr", "Missing PT-BR", "No standard Brazilian Portuguese, external or embedded (inspected items only)", "primary"],
  ["ptbr_available", "ptbr_available", "PT-BR available", "Standard Brazilian Portuguese for every video, external or embedded", "primary"],
  ["ptbr_embedded", "ptbr_embedded", "Embedded PT-BR", "A standard Brazilian Portuguese track inside the video", "primary"],
  ["needs_review", "needs_review", "Needs review", "Generic, partial or SDH-only Portuguese, or conflicting metadata", "primary"],
  ["translatable", "translatable", "Ready to translate", "English source and nothing Portuguese", "primary"],
  ["discovery_incomplete", "discovery_incomplete", "Discovery incomplete", "Embedded subtitles not inspected yet, or inspection failed", "primary"],
  ["ptbr_external", "ptbr_external", "External PT-BR", "A standard .pt-BR subtitle file next to the video", "source"],
  ["generic_pt", "generic_pt", "Generic PT", "Portuguese not confirmed as Brazilian (external or embedded)", "source"],
  ["extract_ptbr", "extract_ptbr", "PT-BR extractable", "Embedded Brazilian Portuguese text track without an external file", "actions"],
  ["extractable", "extractable", "English extractable", "Embedded English text track eligible for extraction", "actions"],
  ["provider_match", "provider_match", "OpenSubtitles match", "A recommended OpenSubtitles PT-BR result is known (searched, not expired)", "actions"],
  ["ambiguous", "ambiguous", "Ambiguous", "External subtitles match more than one video", "problems"],
  ["probe_error", "probe_error", "Probe errors", "Embedded subtitle inspection failed", "problems"],
];
const FILTER_GROUPS = [
  ["source", "PT-BR source"],
  ["actions", "Available actions"],
  ["problems", "Problems"],
];
const SORTS = [["title", "Title"], ["episode", "Show / episode"], ["name", "File name"], ["category", "Coverage"], ["path", "Folder"], ["updated", "Recently updated"]];

function stateFromParams(params, libraries, settings) {
  const lib = libraries.some((l) => l.key === params.get("lib")) ? params.get("lib") : libraries[0]?.key;
  return {
    lib,
    q: params.get("q") || "",
    categories: params.getAll("cat").filter((c) => CATEGORY[c]),
    ...Object.fromEntries(QUICK_FILTERS.map(([key]) => [key, params.get(key) === "1"])),
    show: params.get("show") || "",
    season: params.get("season") || "",
    sort: params.get("sort") || (libraries.find((l) => l.key === lib)?.kind === "tv" ? "episode" : "title"),
    order: params.get("order") === "desc" ? "desc" : "asc",
    page: Math.max(1, Number(params.get("page") || 1)),
    page_size: settings?.preferences?.page_size || 50,
    selected: new Set(),
    allMatching: false,
    wholeSeason: false,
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

function itemSeason(item) {
  return item.season === null ? "Unknown season" : item.season === 0 ? "Specials" : `Season ${item.season}`;
}

function itemName(item) {
  if (item.kind === "episode") {
    return html`<span class="cell-title">${item.episode_code ? html`<span class="ep">${item.episode_code}</span>` : ""}${item.display_name}</span>
      <span class="cell-sub">${item.show_name} · ${itemSeason(item)}</span>`;
  }
  return html`<span class="cell-title">${item.title}</span><span class="cell-sub truncate" title="${item.rel_path}">${item.display_name}</span>`;
}

function langTag(value, strong = false) {
  return html`<code class="tag ${strong ? "tag-strong" : ""}">${value}</code>`;
}

/** External files and embedded tracks of a row, labelled in text (never color only). */
function subtitleSources(item) {
  const external = item.external_tags.length ? item.external_tags.map((t) => langTag(t, t === "pt-BR")) : html`<span class="muted">none</span>`;
  let embedded;
  if (item.embedded_count === null) embedded = html`<span class="muted" title="Run Discover embedded">not inspected</span>`;
  else if (!item.embedded_count) embedded = html`<span class="muted">none</span>`;
  else embedded = item.embedded_languages.map((l) => langTag(l, l === "pt-BR"));
  return html`<div class="src-line" title="External subtitle files next to the video"><span class="src-label">External</span><span>${external}</span></div>
    <div class="src-line" title="Subtitle tracks inside the video"><span class="src-label">Embedded</span><span>${embedded}
      ${item.probe_status === "error" ? badge("Probe error", "danger") : ""}</span></div>`;
}

function rowMenu(item) {
  return menuButton({
    label: "More actions",
    attrsMap: { "aria-describedby": `item-${item.id}-title` },
    items: [
      { label: "Open details", icon: "eye", attrs: { "data-row-tab": "overview", "data-id": item.id } },
      { label: "Find subtitles", icon: "globe", attrs: { "data-row-tab": "find", "data-id": item.id } },
      { label: "External subtitles", icon: "file", hint: fmtInt(item.external_count), attrs: { "data-row-tab": "external", "data-id": item.id } },
      { label: "Embedded tracks", icon: "layers", hint: item.embedded_count === null ? "?" : fmtInt(item.embedded_count), attrs: { "data-row-tab": "embedded", "data-id": item.id } },
      { label: "Subtitle history", icon: "history", attrs: { "data-row-tab": "history", "data-id": item.id } },
      { sep: true },
      { label: "Extract English…", icon: "extract", disabled: item.extract_status !== "ELIGIBLE", title: item.extract_reason || "", attrs: { "data-row-extract": item.id } },
      { label: "Plan translation…", icon: "translate", disabled: item.translate_status !== "TRANSLATE", title: item.translate_reason || "", attrs: { "data-row-translate": item.id } },
    ],
  });
}

function rows(items, state) {
  return items.map((item) => {
    const checked = state.selected.has(item.id) || state.allMatching || state.wholeSeason;
    return html`<tr data-id="${item.id}" class="${checked ? "selected" : ""}">
    <td class="col-check"><input type="checkbox" data-select="${item.id}" aria-label="Select ${item.display_name}"
      ${checked ? "checked" : ""} ${state.allMatching || state.wholeSeason ? "disabled" : ""}></td>
    <td><button type="button" class="link-button" data-open="${item.id}" id="item-${item.id}-title">${itemName(item)}</button></td>
    <td data-label="PT-BR coverage" data-coverage="${item.coverage_status || ""}">${coverageBadge(item.coverage_status, item.coverage_reason)}
      <div class="cell-sub cell-clamp reason">${item.coverage_reason || ""}</div></td>
    <td data-label="Subtitles" class="small">${subtitleSources(item)}</td>
    <td data-label="Recommendation" data-recommendation="${item.recommendation?.code || ""}"><div class="rec-cell">${recommendationBadge(item.recommendation, { short: true })}
      ${item.recommendation?.code === "none" ? "" : html`<span class="rec-next">Next: ${actionBadge(item.coverage_action)}</span>`}</div></td>
    <td class="col-actions col-menu">${rowMenu(item)}</td>
  </tr>`;
  });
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

// ======================================================================= media details

const LANGUAGE_LABEL = { "pt-BR": "PT-BR", "pt-PT": "European PT", pt: "Generic PT", en: "English", other: "Other" };

function normalizedLanguage(t) {
  const n = t.normalized;
  if (!n) return html`<span class="muted">—</span>`;
  if (n.conflict) return badge("Conflict", "danger", n.conflict);
  const label = LANGUAGE_LABEL[n.language] || (n.language ? n.language : "Unknown");
  const tone = n.language === "pt-BR" ? "success" : n.language === "pt" || n.language === "pt-PT" ? "teal" : n.language === "en" ? "info" : "muted";
  return badge(label, tone, `From the ${n.language_basis || "metadata"}${n.refined_by_title ? " (title refines the tag)" : ""}`);
}

function dispositionText(t) {
  if (!t.disposition) return html`<span class="muted" title="Probed before dispositions were recorded; refresh discovery">not recorded</span>`;
  const set = Object.entries(t.disposition).filter(([, v]) => v).map(([k]) => k);
  return set.length ? set.join(", ") : html`<span class="muted">none</span>`;
}

function englishCell(t) {
  if (t.eligible) {
    return html`${t.selected ? badge("selected", "success", "CLI default choice for English extraction") : badge("eligible", "info")}
      <button type="button" class="btn btn-xs" data-extract-track="${t.subtitle_stream_index}" data-video="${t.video_file}">${icon("extract", { size: 14 })} Extract EN</button>`;
  }
  if (t.normalized && t.normalized.language === "en") return html`<span class="muted small">${t.ineligible_reason || "not eligible"}</span>`;
  return "";
}

function ptbrCell(t) {
  if (!t.ptbr_eligible) return "";
  return html`${t.ptbr_selected ? badge("default", "success", "Chosen when extracting PT-BR without picking a track") : ""}
    <button type="button" class="btn btn-xs" data-extract-ptbr-track="${t.subtitle_stream_index}" data-video="${t.video_file}">${icon("extract", { size: 14 })} Extract PT-BR</button>`;
}

function trackTable(item) {
  if (item.embedded === null) {
    return emptyState("Not inspected yet", html`Embedded tracks are unknown until <strong>Discover embedded</strong> runs for this item.`, "", "search");
  }
  if (!item.embedded.length) return emptyState("No embedded subtitles", "The video files contain no subtitle streams.", "", "layers");
  const multiVideo = new Set(item.embedded.map((t) => t.video_file)).size > 1;
  return html`<div class="table-wrap"><table class="table compact table-cards track-table">
    <thead><tr><th>Track</th><th>Language</th><th>Title</th><th>Format</th><th>Flags</th><th class="col-actions">Extraction</th></tr></thead>
    <tbody>${item.embedded.map((t) => html`<tr data-stream="${t.stream_index}">
      <td class="top"><strong class="nums">#${t.stream_index}</strong><div class="cell-sub">subtitle ${t.subtitle_stream_index}</div>
        ${multiVideo ? html`<div class="cell-sub truncate" title="${t.video_file}">${t.video_file}</div>` : ""}</td>
      <td class="top" data-label="Language"><span data-normalized>${normalizedLanguage(t)}</span>
        <div class="cell-sub">tag ${t.raw_language_tag ? html`<code>${t.raw_language_tag}</code>` : "none"}</div></td>
      <td class="top wrap" data-label="Title">${t.title || html`<span class="muted">—</span>`}</td>
      <td class="top" data-label="Format"><code>${t.codec || "?"}</code>
        <div class="cell-sub">${badge(t.codec_kind, t.codec_kind === "text" ? "info" : t.codec_kind === "image" ? "warning" : "muted",
          t.codec_kind === "image" ? "Plays in the video player; cannot be extracted to SRT without OCR" : "")}</div></td>
      <td class="top small" data-label="Flags">${t.normalized && t.normalized.variant !== "standard"
        ? html`<div class="track-flags">${trackVariantBadges(t.normalized)}</div>` : html`<span>standard</span>`}
        <div class="cell-sub">${dispositionText(t)}</div></td>
      <td class="col-actions top" data-label="Extraction"><div class="track-actions">${englishCell(t)}${ptbrCell(t)}</div></td>
    </tr>`)}</tbody></table></div>`;
}

const ACTION_HINT = {
  none: "Subtitles are available; no translation is needed.",
  extract_pt_br: "Optional: write the embedded PT-BR track as an external .pt-BR.srt (no OpenAI calls, no cost).",
  extract_en: "Extract the embedded English track first; translation then uses the extracted file.",
  translate: "An English source exists and no Portuguese subtitle was found.",
  review: "Check the existing Portuguese subtitles before deciding to translate.",
  discover: "Run Discover embedded so existing embedded subtitles are known.",
  refresh: "Embedded discovery failed; refresh it before deciding.",
};

function yesNo(value, yes = "Yes", no = "No") {
  return value ? html`<span class="yes">${icon("check", { size: 14 })}${yes}</span>` : html`<span class="no">${icon("minus", { size: 14 })}${no}</span>`;
}

function coveragePanel(item) {
  const c = item.coverage;
  if (!c) return html`<section class="detail-panel" data-item-coverage>${emptyState("Coverage not evaluated", "Run a scan to evaluate this item.")}</section>`;
  const meta = COVERAGE[c.status] || { tone: "muted", label: c.status };
  const videos = c.videos || [];
  const evidence = c.evidence || [];
  return html`<section class="detail-panel" data-item-coverage>
    <h3>${icon("captions", { size: 16 })} Effective PT-BR coverage</h3>
    <div class="answer tone-${meta.tone}"><span class="answer-icon">${icon(meta.tone === "success" ? "checkCircle" : meta.tone === "danger" || meta.tone === "warning" ? "alert" : "info")}</span>
      <div><h4>${coverageBadge(c.status, c.reason)}</h4><p>${c.reason}</p></div></div>
    <ul class="source-list">
      <li><span>External PT-BR file</span>${yesNo(c.pt_br_external)}</li>
      <li><span>Embedded PT-BR track</span>${yesNo(c.pt_br_embedded)}</li>
      <li title="Portuguese without a Brazil tag is never counted as PT-BR"><span>Generic Portuguese <span class="muted xsmall">(kept separate)</span></span>${yesNo(c.generic_pt, "Present", "None")}</li>
      <li><span>English source</span>${c.en_external ? yesNo(true, "External file") : c.en_embedded ? yesNo(true, "Embedded only") : yesNo(false, "", "None")}</li>
    </ul>
    ${videos.length > 1 ? html`<h4 class="subhead">Per video</h4><ul class="source-list">${videos.map((v) => html`<li><span class="file-name">${v.video}</span>
      <span>${v.pt_br ? badge("PT-BR", "success") : badge("No PT-BR", "muted")} ${v.probe !== "ok" ? badge(v.probe === "error" ? "Probe failed" : "Not inspected", "orange") : ""}</span></li>`)}</ul>` : ""}
    ${evidence.length ? html`<details class="refine" open><summary>Evidence (${fmtInt(evidence.length)})</summary>
      <ul class="evidence-list">${evidence.map((ev) => html`<li>${evidenceText(ev)}</li>`)}</ul></details>` : ""}
    ${(c.notes || []).map((n) => html`<p class="muted small">${n}</p>`)}
  </section>`;
}

function recommendationPanel(item) {
  const rec = item.recommendation;
  const c = item.coverage || {};
  return html`<section class="detail-panel" data-item-recommendation>
    <h3>${icon("bulb", { size: 16 })} Recommended action</h3>
    ${rec ? html`<p>${recommendationBadge(rec)}</p><p class="small">${rec.detail}</p>
      ${PROVIDER_STATE[rec.provider] ? html`<p class="muted small">${icon("globe", { size: 14 })} ${PROVIDER_STATE[rec.provider]}.</p>` : ""}`
      : html`<p class="muted">No recommendation yet.</p>`}
    <dl class="kv">
      <dt>Next step</dt><dd>${actionBadge(c.action)} <div class="cell-sub">${ACTION_HINT[c.action] || ""}</div></dd>
      <dt>Translation</dt><dd>${decisionBadge(item.translate_status)} <div class="cell-sub">${item.translate_reason}</div></dd>
      <dt>Extraction</dt><dd>${decisionBadge(item.extract_status)} <div class="cell-sub">${item.extract_reason}</div></dd>
    </dl>
    <p class="muted xsmall">Recommendations are advisory: nothing runs until you review and confirm a plan.</p>
  </section>`;
}

function overviewPanel(item) {
  const blocked = item.coverage && item.coverage.status && item.translate_status === "SKIP" && item.coverage.action !== "translate";
  return html`<div class="stack">
    ${item.ambiguous.length ? callout("danger", html`<strong>Ambiguous association.</strong> ${item.ambiguous.join("; ")}`) : ""}
    ${item.probe_error ? callout("warning", html`<strong>Probe error:</strong> ${item.probe_error}`) : ""}
    <div class="detail-grid">${coveragePanel(item)}${recommendationPanel(item)}</div>
    ${(item.coverage?.language_mismatches || []).map((m) => callout("danger", html`${icon("alert", { size: 14 })} <strong>Language mismatch:</strong>
      <code>${m.file}</code> is labelled ${m.declared || m.role} but its text is ${m.detected || "another language"}; it is not counted as ${m.role}.`))}
    ${blocked && item.coverage.blocker ? callout("info", html`Translation is not offered: ${item.coverage.blocker.reason}.
      To retranslate anyway, use <strong>Translate…</strong> on an English subtitle in External subtitles and confirm the override explicitly.`) : ""}
    <section class="detail-panel"><h3>${icon("folder", { size: 16 })} Files</h3><dl class="kv">
      <dt>Folder</dt><dd><code>${item.rel_dir || "(library root)"}</code></dd>
      <dt>Video files</dt><dd>${item.video_files.map((v) => html`<code class="block">${v}</code>`)}</dd>
      ${item.kind === "episode" ? html`<dt>Episode</dt><dd>${item.show_name} · ${item.season_label || itemSeason(item)} · ${item.episode_code || "no episode code"}</dd>` : ""}
      <dt>Inventory updated</dt><dd>${fmtDate(item.updated_at)}</dd>
      <dt>Embedded inspected</dt><dd>${item.probed_at ? fmtDate(item.probed_at) : "not yet"}</dd>
    </dl></section>
  </div>`;
}

function classification(s) {
  if (s.is_brazilian_portuguese) return badge("PT-BR", "success");
  if (s.is_generic_portuguese) return badge("Generic PT", "teal", "Portuguese without a Brazil tag: not counted as PT-BR");
  if (s.is_english) return badge("English", "info");
  if (s.is_unlabeled) return badge("Unlabeled", "violet");
  return badge("Other", "muted");
}

function languageVerification(s) {
  const v = s.verification;
  if (!s.language_tag) return html`<span class="muted">No declared language</span>`;
  const declared = html`<div class="cell-sub">Declared: <code class="tag">${s.language_tag}</code></div>`;
  if (!v || v.status === "not_checked") {
    return html`${declared}<div class="cell-sub">Detected: Not determined</div>
      <div>${badge("Unverified", "muted", v?.stale ? v.reason : "Language verification has not been run for this file")}</div>
      ${v?.stale ? html`<div class="cell-sub">${v.reason}</div>` : ""}`;
  }
  const detected = v.detected_name || "Not determined";
  if (v.status === "mismatch") {
    return html`${declared}<div class="cell-sub">Detected: <strong>${detected}</strong></div>
      <div>${badge(html`${icon("alert", { size: 12 })} Language mismatch`, "danger", v.reason)}</div>
      <div class="cell-sub text-danger">Not counted as ${s.language_tag}. ${v.reason}</div>`;
  }
  if (v.status === "match") {
    return html`${declared}<div class="cell-sub">Detected: ${detected}</div>
      <div>${badge(html`${icon("check", { size: 12 })} Language consistent`, "success", v.reason)}</div>
      ${s.is_brazilian_portuguese ? html`<div class="cell-sub">Brazilian variant is based on metadata.</div>` : ""}`;
  }
  return html`${declared}<div class="cell-sub">Detected: Not determined</div>
    <div>${badge("Unverified", "warning", v.reason)}</div><div class="cell-sub">${v.reason}</div>`;
}

function externalPanel(item) {
  if (!item.external.length) {
    return emptyState("No external subtitles", "No subtitle files next to this video are associated with it.", "", "file");
  }
  return html`<div class="table-wrap"><table class="table compact table-cards">
      <thead><tr><th>File</th><th>Language</th><th>Classification</th><th>Content language</th><th class="col-actions">Actions</th></tr></thead>
      <tbody>${item.external.map((s) => html`<tr>
        <td class="top"><span class="file-name">${s.filename}</span></td>
        <td class="top" data-label="Language">${s.language_tag ? html`<code class="tag">${s.language_tag}</code>` : html`<span class="muted">unlabeled</span>`}</td>
        <td class="top" data-label="Classification">${classification(s)}
          ${s.attributes.length ? html`<div class="track-flags cell-sub">${s.attributes.map((a) => badge(a, "warning"))}</div>` : ""}
          ${s.is_specialized_variant ? html`<div class="cell-sub">Specialized variant: not full coverage</div>` : ""}</td>
        <td class="top" data-label="Content language" data-language-check>${languageVerification(s)}</td>
        <td class="col-actions top"><div class="track-actions">
          ${s.language_tag && s.filename.toLowerCase().endsWith(".srt") ? html`<button type="button" class="btn btn-xs" data-verify-file="${s.filename}"
            title="Detect the language of this subtitle's text (read-only, offline, no cost)">${icon("search", { size: 14 })} Verify language</button>` : ""}
          <button type="button" class="btn btn-xs" data-translate-file="${s.filename}" title="Open in Translate with this file as the source">${icon("translate", { size: 14 })} Translate…</button>
          ${s.filename.toLowerCase().endsWith(".srt") ? html`${item.auto_sync ? html`<button type="button" class="btn btn-xs" data-sync-file="${s.filename}"
            title="Align automatically to the video's audio or a reference subtitle (local analysis, review before applying)">${icon("sparkles", { size: 14 })} Auto Sync…</button>` : ""}
          <button type="button" class="btn btn-xs" data-timing-file="${s.filename}"
            title="Shift every timestamp by a constant offset (read-only preview first)">${icon("clock", { size: 14 })} Adjust timing…</button>
          <button type="button" class="btn btn-xs btn-danger" data-delete-file="${s.filename}"
            title="Remove this subtitle file after a verified backup (no video is modified)">${icon("x", { size: 14 })} Delete subtitle…</button>` : ""}</div></td>
      </tr>`)}</tbody></table></div>
    ${item.backups ? html`<p class="small">${icon("archive", { size: 14 })} ${fmtInt(item.backups)} verified backup(s).
      <button type="button" class="link-button link-inline" data-goto-tab="history">Open subtitle history</button></p>` : ""}`;
}

function detailTitle(item) {
  return item.kind === "episode" ? `${item.show_name} ${item.episode_code || ""}`.trim() : item.title;
}

export function batchTranslateDialog({ library, selection, settings, onStarted }) {
  const d = settings.defaults;
  const modal = openModal({
    title: "Plan translation",
    subtitle: badge("Paid · OpenAI (estimate)", "warning"),
    body: html`<form class="form-grid" data-batch>
      <div class="callout callout-info span-2">${icon("layers")}<div><strong>Scope:</strong> ${selection.label}
        <div class="small">The plan is a read-only preview: eligibility, skip reasons, output names and estimated cost are
        computed now and must be confirmed before anything runs.</div></div></div>
      <div class="field"><label for="b-model">Model</label><select id="b-model" name="model" data-model-select>
        ${modelOptions(settings.models, d.model)}</select>
        ${modelPriceHint(settings.models, d.model)}</div>
      <div class="field"><label for="b-size">Batch size</label>
        <input id="b-size" name="batch_size" type="number" min="1" max="${settings.max_batch_size}" value="${d.batch_size}" required>
        <small>Subtitle entries per OpenAI request.</small></div>
      <div class="field"><label for="b-budget">Estimated spending ceiling (USD)</label>
        <input id="b-budget" name="budget" type="number" min="0.01" step="0.01" value="${d.budget_usd ?? ""}" placeholder="No ceiling">
        <small>Local estimate checked before each file and batch; not an OpenAI billing cap.</small></div>
      <div class="field"><span class="field-label">Languages</span><div class="static">English → Brazilian Portuguese (pt-BR)</div>
        <small>Library batches follow the CLI scanner, which recognizes English sources and Portuguese targets.</small></div>
      <p class="muted small span-2">Items that already have Brazilian Portuguese subtitles (external files or
        embedded tracks), only generic/SDH Portuguese, conflicting metadata, or uninspected embedded
        subtitles are excluded automatically, with the reason shown in the plan. Batches have no override.</p>
      <label class="check span-2"><input type="checkbox" name="include_variants">
        <span>Include forced/SDH/HI/CC English variants as sources (CLI <code>--include-variants</code>)</span></label>
      <div class="form-actions span-2"><button type="button" class="btn btn-ghost" data-close>Cancel</button>
        <button class="btn btn-primary" type="submit">${icon("eye", { size: 16 })} Preview plan</button></div>
    </form>`,
  });
  const form = $("[data-batch]", modal.content);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const button = $("button[type=submit]", form);
    button.disabled = true;
    button.textContent = "Building plan…";
    const page = pageToken();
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
      if (!page.stale()) confirmPlan(plan, { onStarted });
    } catch (error) {
      button.disabled = false;
      button.textContent = "Preview plan";
      toast(error.message, "danger");
    }
  });
}

export async function planLanguageVerification(library, body, onStarted) {
  const page = pageToken();
  try {
    const plan = await api.post("/api/plans/language-verification", { library, ...body });
    if (!page.stale()) confirmPlan(plan, { onStarted });
  } catch (error) {
    toast(error.message, "danger");
  }
}

export async function planSubtitleDeletion(item, filename, onStarted, button) {
  const page = pageToken();
  if (button) button.disabled = true;
  try {
    // Read-only: creating the plan removes nothing; the dialog asks for confirmation.
    const plan = await api.post("/api/plans/delete-subtitle", { item_id: item.id, filename });
    if (!page.stale()) confirmPlan(plan, { onStarted });
  } catch (error) {
    toast(error.message, "danger");
  }
  if (button) button.disabled = false;
}

export async function planExtraction(library, body, onStarted) {
  const page = pageToken();
  try {
    toast(`Building ${body.language === "pt-BR" ? "PT-BR" : "English"} extraction plan (probing changed videos)…`);
    const plan = await api.post("/api/plans/extraction", { library, ...body });
    if (!page.stale()) confirmPlan(plan, { onStarted });
  } catch (error) {
    toast(error.message, "danger");
  }
}

// ======================================================================= library view

export async function libraryView(root, params, ctx) {
  const [libraries, settings] = await Promise.all([api.get("/api/libraries"), ctx.settings()]);
  ctx.setCrumbs([{ label: "Library" }]);
  if (!libraries.length) {
    setHTML(root, html`${pageHeader({ title: "Library" })}<section class="card">${emptyState("No libraries configured",
      html`Set <code>ST_MOVIES_ROOT</code> / <code>ST_TV_ROOT</code> on the server.`, "", "library")}</section>`);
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
  let stopped = false;
  let panelOpen = readPref(PANEL_PREF, "closed") === "open";
  const library = () => libraries.find((l) => l.key === state.lib) || libraries[0];
  const isTv = () => library().kind === "tv";
  ctx.setCrumbs([{ label: "Library", href: "#/library" }, { label: library().label }]);

  const chip = ([key, , label, hint]) => html`<button type="button" class="chip" data-quick="${key}" title="${hint}"
    aria-pressed="${String(state[key])}">${label}</button>`;

  setHTML(root, html`${pageHeader({
      title: "Library",
      description: "External subtitle files and embedded tracks for every video. PT-BR coverage counts both; browsing is read-only.",
      actions: html`<button type="button" class="btn" data-scan="library" title="Re-read the folder structure and external subtitle files">${icon("refresh", { size: 16 })} Scan</button>
        <button type="button" class="btn" data-scan="coverage" title="Inspect embedded subtitle tracks with ffprobe (read-only)">${icon("search", { size: 16 })} Discover embedded</button>
        ${menuButton({
          label: "Export the filtered list", text: "Export", iconName: "download", btnClass: "btn",
          items: [{ heading: "Current filters" },
            { label: "Export JSON", icon: "file", href: "#", download: true, attrs: { "data-export": "json" } },
            { label: "Export CSV", icon: "file", href: "#", download: true, attrs: { "data-export": "csv" } }],
        })}`,
    })}
    <div class="library-head">
      <nav class="tabs" aria-label="Libraries">${libraries.map((l) => html`<a class="tab" href="#/library?lib=${l.key}" data-lib="${l.key}"
        ${l.key === state.lib ? html`aria-current="page"` : ""}>${icon(l.kind === "tv" ? "tv" : "film", { size: 16 })}${l.label}
        <span class="count">${fmtInt(l.items)}</span></a>`)}</nav>
      <span class="freshness" data-freshness></span>
    </div>
    <div data-banner></div>
    <section class="card" aria-label="${library().label} items">
      <div class="toolbar" role="search">
        <label class="search">${icon("search", { size: 16 })}<span class="visually-hidden">Search</span><input type="search" placeholder="Search title, file or folder"
          value="${state.q}" data-search aria-keyshortcuts="/"></label>
        <select data-show aria-label="Show" ${isTv() ? "" : "hidden"}><option value="">All shows</option></select>
        <select data-season aria-label="Season" ${isTv() ? "" : "hidden"}><option value="">All seasons</option></select>
        <span class="sort-control"><select data-sort aria-label="Sort by">
          ${SORTS.map(([v, l]) => html`<option value="${v}" ${state.sort === v ? "selected" : ""}>${l}</option>`)}</select>
          <button type="button" class="btn btn-icon" data-order></button></span>
        <button type="button" class="btn" data-filters-toggle aria-controls="library-filters" aria-expanded="${String(panelOpen)}">
          ${icon("filter", { size: 16 })} Filters <span class="filter-count" data-filter-count hidden></span></button>
      </div>
      <div class="toolbar"><div class="chips" role="group" aria-label="Quick filters">${QUICK_FILTERS.filter((f) => f[4] === "primary").map(chip)}</div></div>
      <div class="filter-panel" id="library-filters" data-filter-panel ${panelOpen ? "" : "hidden"}>
        ${FILTER_GROUPS.map(([group, title]) => html`<div class="filter-group" role="group" aria-labelledby="fg-${group}">
          <span class="filter-group-title" id="fg-${group}">${title}</span>
          <div class="chips">${QUICK_FILTERS.filter((f) => f[4] === group).map(chip)}</div></div>`)}
        <div class="filter-group" role="group" aria-labelledby="fg-external">
          <span class="filter-group-title" id="fg-external">External subtitle files (CLI category)</span>
          <div class="chips">${CATEGORY_ORDER.map((c) => html`<button type="button" class="chip" data-cat="${c}" title="${CATEGORY[c].hint}"
            aria-pressed="${String(state.categories.includes(c))}"><span class="dot tone-${CATEGORY[c].tone}"></span>${CATEGORY[c].label}</button>`)}</div></div>
      </div>
      <div class="active-filters" data-active-filters hidden></div>
      <div class="bulk-bar" data-selection hidden></div>
      <div data-table></div>
      <div data-pages></div>
      <p class="visually-hidden" role="status" data-status></p>
    </section>`);

  const banner = $("[data-banner]", root);
  const table = $("[data-table]", root);
  const pages = $("[data-pages]", root);
  const selectionBar = $("[data-selection]", root);
  const activeBox = $("[data-active-filters]", root);
  const statusLine = $("[data-status]", root);
  const searchInput = $("[data-search]", root);

  const renderOrder = () => {
    const button = $("[data-order]", root);
    const asc = state.order === "asc";
    button.setAttribute("aria-label", `Sort order: ${asc ? "ascending" : "descending"}. Toggle`);
    button.title = asc ? "Ascending" : "Descending";
    setHTML(button, icon(asc ? "arrowUp" : "arrowDown", { size: 16 }));
  };

  const renderBanner = () => {
    const lib = library();
    const scan = lib.last_successful_scan;
    setHTML($("[data-freshness]", root), html`${freshnessBadge(lib)}${scan ? html`<span>· ${fmtInt(scan.items)} items · ${fmtInt(scan.directories)} folders</span>` : ""}`);
    const notes = [];
    if (lib.freshness === "unavailable") notes.push(callout("info", "This library has not been scanned yet. Run a scan to build the inventory."));
    if (lib.freshness === "stale") notes.push(callout("warning", html`Showing the last valid inventory
      (${scan ? fmtDate(scan.finished_at) : "unknown"}). It may be out of date because the last scan failed or the NAS is unavailable.`));
    if (lib.freshness === "partial") notes.push(callout("warning", html`The last scan completed with
      ${scan.errors.length} problem(s); some folders may be missing.`));
    setHTML(banner, notes);
    for (const a of $all("[data-export]", root)) a.href = exportHref(state, a.dataset.export);
  };

  const filtersActive = () => Boolean(state.q || state.categories.length || QUICK_FILTERS.some(([k]) => state[k]));
  const seasonInfo = () => seasons.find((s) => s.key === state.season);
  // "season" = the whole show/season regardless of other filters.
  const scopeKind = () => (state.wholeSeason ? "season" : state.allMatching ? "all_matching" : "selection");

  const renderFilters = () => {
    for (const el of $all("[data-quick]", root)) el.setAttribute("aria-pressed", String(state[el.dataset.quick]));
    for (const el of $all("[data-cat]", root)) el.setAttribute("aria-pressed", String(state.categories.includes(el.dataset.cat)));
    if (searchInput.value.trim() !== state.q) searchInput.value = state.q;
    const hidden = QUICK_FILTERS.filter(([k, , , , g]) => g !== "primary" && state[k]).length + state.categories.length;
    const count = $("[data-filter-count]", root);
    count.hidden = !hidden;
    count.textContent = String(hidden);
    $("[data-filters-toggle]", root).setAttribute("aria-label", `Filters${hidden ? ` (${hidden} active in the panel)` : ""}`);
    const active = [];
    if (state.q) active.push(["q", `Search: “${state.q}”`]);
    if (state.show) active.push(["show", `Show: ${state.show}`]);
    if (state.season) active.push(["season", seasonName(state.season)]);
    for (const [key, , label] of QUICK_FILTERS) if (state[key]) active.push([`quick:${key}`, label]);
    for (const c of state.categories) active.push([`cat:${c}`, `External: ${CATEGORY[c].label}`]);
    activeBox.hidden = !active.length;
    setHTML(activeBox, active.length ? html`<span class="chip-label">Active filters</span>${active.map(([key, label]) => html`<span class="filter-chip">${label}
        <button type="button" data-remove-filter="${key}" aria-label="Remove filter: ${label}" title="Remove filter">${icon("x", { size: 12 })}</button></span>`)}
      <button type="button" class="btn btn-ghost btn-xs" data-clear-filters>Clear all</button>` : "");
  };

  const SCOPE_BADGE = {
    selection: ["Selected items", "muted"], all_matching: ["All matching filters", "info"],
    season: ["Entire season", "violet"], library: ["Entire library", "warning"],
  };

  const renderSelection = () => {
    const season = seasonInfo();
    const count = state.wholeSeason ? season?.episodes || 0 : state.allMatching ? listing?.total || 0 : state.selected.size;
    selectionBar.hidden = count === 0 && !(listing && listing.total);
    selectionBar.classList.toggle("has-selection", count > 0);
    const where = [state.show, state.season ? seasonName(state.season) : ""].filter(Boolean).join(" · ");
    const kind = state.wholeSeason ? "season" : state.allMatching ? (filtersActive() || where ? "all_matching" : "library") : "selection";
    const what = state.wholeSeason ? "in the entire season" : state.allMatching
      ? (filtersActive() || where ? "matching the filters" : "in the entire library")
      : "selected";
    setHTML(selectionBar, html`<div class="bulk-summary">${count ? badge(...SCOPE_BADGE[kind], "Batch actions apply to exactly this scope; the server verifies it again")
        : icon("layers", { size: 16 })}
        <span data-scope-summary><strong>${fmtInt(count)}</strong> ${count === 1 ? "item" : "items"} ${what}${where ? html` · <strong>${where}</strong>` : ""}</span></div>
      <div class="btn-group selection-bar">
        ${listing && listing.total ? html`<button type="button" class="btn btn-xs btn-ghost" data-select-all aria-pressed="${String(state.allMatching)}">${state.allMatching
          ? "Select individual items" : `Select all ${fmtInt(listing.total)} matching`}</button>` : ""}
        ${state.show && state.season && season ? html`<button type="button" class="btn btn-xs btn-ghost" data-whole-season aria-pressed="${String(state.wholeSeason)}"
          title="Every episode of this season, ignoring the other filters">${state.wholeSeason ? "Use filters again" : `Entire ${seasonName(state.season)} (${fmtInt(season.episodes)})`}</button>` : ""}
        ${count ? html`<button type="button" class="btn btn-xs btn-ghost" data-clear>${icon("x", { size: 14 })} Clear</button>` : ""}
      </div>
      ${count ? html`<div class="bulk-actions">
        <button type="button" class="btn btn-sm" data-bulk-find title="Search OpenSubtitles (no downloads, no allowance used)">${icon("search", { size: 16 })} Find subtitles</button>
        <button type="button" class="btn btn-sm" data-bulk-download title="Plan downloads from stored search results (uses allowance only after confirmation)">${icon("download", { size: 16 })} Download subtitles</button>
        <button type="button" class="btn btn-sm btn-primary" data-bulk-translate title="Plan a paid OpenAI translation (estimate shown before confirming)">${icon("translate", { size: 16 })} Plan translation</button>
        ${menuButton({
          label: "More batch actions", text: "More", iconName: "more", btnClass: "btn btn-sm",
          items: [
            { label: "Discover embedded", icon: "search", attrs: { "data-bulk-discover": "" }, title: "Inspect embedded subtitles of this scope only (read-only)" },
            { label: "Extract PT-BR…", icon: "extract", attrs: { "data-bulk-extract-ptbr": "" }, title: "Extract embedded Brazilian Portuguese tracks (no OpenAI calls)" },
            { label: "Extract English…", icon: "extract", attrs: { "data-bulk-extract": "" }, title: "Extract embedded English tracks (no OpenAI calls)" },
            { label: "Verify subtitle languages…", icon: "search", attrs: { "data-bulk-verify-language": "" }, title: "Detect the language of the selected items' labelled subtitles (read-only, offline, no cost)" },
            { label: "Auto Sync…", icon: "sparkles", attrs: { "data-bulk-sync": "" }, title: "Analyze subtitle timing against the audio or a reference subtitle (local, no files changed)" },
          ],
        })}</div>` : html`<span class="muted xsmall bulk-hint">Select rows, or select all matching items, to run a batch action.</span>`}`);
  };

  // Any filter change invalidates the selection: ids chosen under other filters
  // must never be carried into a batch operation unnoticed.
  const resetSelection = () => {
    state.selected.clear();
    state.allMatching = false;
    state.wholeSeason = false;
  };

  const tableMarkup = () => html`<div class="table-wrap"><table class="table table-cards library-table">
    <thead><tr><th class="col-check"><input type="checkbox" data-select-page aria-label="Select all items on this page"
        ${state.allMatching || state.wholeSeason ? "checked disabled" : ""}></th>
      <th>${isTv() ? "Episode" : "Movie"}</th><th>PT-BR coverage</th><th>Subtitles</th><th>Recommendation</th>
      <th class="col-actions"><span class="visually-hidden">Actions</span></th></tr></thead>
    <tbody>${rows(listing.items, state)}</tbody></table></div>`;

  const setBusy = (busy) => {
    // Rows from the previous filters stay visible but cannot be selected or acted on.
    table.classList.toggle("is-loading", busy);
    table.inert = busy;
    if (busy) table.setAttribute("aria-busy", "true");
    else table.removeAttribute("aria-busy");
  };

  const load = async () => {
    if (stopped) return; // a late debounce or season load after leaving the page
    syncUrl(state);
    renderBanner();
    renderFilters();
    if (controller) controller.abort();
    controller = new AbortController();
    if (table.firstElementChild && listing) setBusy(true);
    else setHTML(table, skeletonRows(8));
    try {
      listing = await api.get("/api/library/items", {
        ...apiFilters(state), sort: state.sort, order: state.order, page: state.page, page_size: state.page_size,
      }, controller.signal);
    } catch (error) {
      if (error.name === "AbortError" || stopped) return;
      setBusy(false);
      setHTML(table, html`<div class="card-body">${errorBox(error.message)}<button type="button" class="btn btn-sm" data-retry>${icon("refresh", { size: 14 })} Retry</button></div>`);
      return;
    }
    if (stopped) return;
    setBusy(false);
    for (const it of listing.items) keyOf.set(it.id, it.item_key);
    if (!listing.items.length) {
      setHTML(table, !library().items
        ? emptyState("Library not scanned yet", "Scan the library to build the inventory of videos and subtitles.",
          html`<button type="button" class="btn btn-primary" data-scan-empty="library">${icon("refresh", { size: 16 })} Scan now</button>`, "library")
        : emptyState("No items match", "Adjust the search or the filters.",
          filtersActive() || state.show || state.season ? html`<button type="button" class="btn" data-clear-filters>Clear all filters</button>` : "", "filter"));
    } else {
      setHTML(table, tableMarkup());
    }
    setHTML(pages, listing.total ? pager({ page: state.page, pages: listing.pages, total: listing.total, pageSize: state.page_size, noun: isTv() ? "episodes" : "movies" }) : "");
    statusLine.textContent = `${fmtInt(listing.total)} ${listing.total === 1 ? "item" : "items"} found`;
    renderSelection();
  };

  const loadShows = async () => {
    const select = $("[data-show]", root);
    if (!isTv()) {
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
    if (!isTv()) {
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

  const openDetail = async (id, initialTab = "overview") => {
    const page = pageToken();
    let item;
    try {
      item = await api.get(`/api/library/items/${id}`);
    } catch (error) {
      if (!page.stale()) toast(error.message, "danger");
      return;
    }
    if (page.stale()) return;
    const one = { [item.id]: item.item_key };
    const tabsId = `detail-${item.id}`;
    const ptbrTracks = (item.embedded || []).filter((t) => t.ptbr_eligible);
    const defaultPtbr = ptbrTracks.some((t) => t.ptbr_selected);
    const optional = defaultPtbr && item.coverage?.status === "PT_BR";
    const tabs = [
      { key: "overview", label: "Overview", icon: "dashboard" },
      { key: "external", label: "External subtitles", icon: "file", count: item.external.length },
      { key: "embedded", label: "Embedded tracks", icon: "layers", count: item.embedded === null ? null : item.embedded.length },
      { key: "find", label: "Find subtitles", icon: "globe" },
      { key: "history", label: "History", icon: "history", count: item.backups || null },
    ];
    const modal = openModal({
      title: detailTitle(item),
      label: "media details",
      subtitle: html`${item.kind === "episode" ? html`<span>${item.season_label || itemSeason(item)}</span><span aria-hidden="true">·</span>` : ""}
        ${coverageBadge(item.coverage_status, item.coverage_reason)}${recommendationBadge(item.recommendation, { short: true })}
        <span class="file-name truncate" title="${item.rel_path}">${item.display_name}</span>`,
      wide: true,
      tabs: tabList({ id: tabsId, tabs, active: initialTab, label: "Media details sections", attr: "data-detail-tab" }),
      body: html`${tabPanel(tabsId, "overview", initialTab, overviewPanel(item))}
        ${tabPanel(tabsId, "external", initialTab, externalPanel(item))}
        ${tabPanel(tabsId, "embedded", initialTab, trackTable(item))}
        ${tabPanel(tabsId, "find", initialTab, "")}
        ${tabPanel(tabsId, "history", initialTab, "")}`,
      footer: html`<p class="footer-note">Nothing runs until you review and confirm a plan.</p>
        <button type="button" class="btn" data-find-subtitles title="Search OpenSubtitles (free) and choose a subtitle to download">${icon("globe", { size: 16 })} Find subtitles</button>
        <button type="button" class="btn" data-plan-extract-ptbr ${defaultPtbr ? "" : "disabled"}
          title="${defaultPtbr ? `Write the embedded Brazilian Portuguese track as a .pt-BR.srt file (no OpenAI calls)${optional ? "; optional, PT-BR is already available" : ""}`
            : "No standard embedded PT-BR text track to extract by default; pick a track in Embedded tracks"}">${icon("extract", { size: 16 })} Extract PT-BR${optional ? " (optional)" : ""}</button>
        <button type="button" class="btn" data-plan-extract ${item.extract_status === "ELIGIBLE" ? "" : "disabled"}
          title="${item.extract_status === "ELIGIBLE" ? "Write the embedded English track as an .en.srt file (no OpenAI calls)" : item.extract_reason}">${icon("extract", { size: 16 })} Extract English</button>
        <button type="button" class="btn ${item.translate_status === "TRANSLATE" ? "btn-primary" : ""}" data-plan-translate ${item.translate_status === "TRANSLATE" ? "" : "disabled"}
          title="${item.translate_status === "TRANSLATE" ? "Plan a paid OpenAI translation (estimate first)" : item.translate_reason}">${icon("translate", { size: 16 })} Plan translation</button>`,
    });
    const dialog = modal.dialog;
    const mounted = {};
    const offs = [];
    const mount = async (key) => {
      if (mounted[key] || (key !== "find" && key !== "history")) return;
      mounted[key] = true;
      const panel = document.getElementById(`${tabsId}-panel-${key}`);
      const off = key === "find"
        ? await mountFindSubtitles(panel, item, { onStarted: started })
        : await mountHistory(panel, item, { onStarted: started });
      offs.push(off);
    };
    const showTab = (key) => {
      const tab = document.getElementById(`${tabsId}-tab-${key}`);
      if (tab) selectTab(tab, { focus: true });
    };
    offs.push(bindTabs(dialog, (key) => mount(key)));
    dialog.addEventListener("close", () => offs.forEach((off) => off && off()));
    mount(initialTab);
    // Plans and tools open on top of the details; cancelling returns here.
    on(dialog, "click", "[data-translate-file]", (_ev, el) => {
      navigate(`/translate?lib=${encodeURIComponent(item.library)}&item=${item.id}&file=${encodeURIComponent(el.dataset.translateFile)}`);
    });
    on(dialog, "click", "[data-extract-track]", (_ev, el) => {
      planExtraction(item.library, {
        item_ids: [item.id],
        item_keys: one,
        track_overrides: { [String(item.id)]: { [el.dataset.video]: Number(el.dataset.extractTrack) } },
      }, started);
    });
    on(dialog, "click", "[data-extract-ptbr-track]", (_ev, el) => {
      planExtraction(item.library, {
        item_ids: [item.id],
        item_keys: one,
        language: "pt-BR",
        track_overrides: { [String(item.id)]: { [el.dataset.video]: Number(el.dataset.extractPtbrTrack) } },
      }, started);
    });
    on(dialog, "click", "[data-plan-extract]", () => planExtraction(item.library, { item_ids: [item.id], item_keys: one }, started));
    on(dialog, "click", "[data-plan-extract-ptbr]", () => {
      planExtraction(item.library, { item_ids: [item.id], item_keys: one, language: "pt-BR" }, started);
    });
    on(dialog, "click", "[data-plan-translate]", () => {
      batchTranslateDialog({ library: item.library, selection: { label: `1 item — ${detailTitle(item)}`, body: { item_ids: [item.id], item_keys: one } }, settings, onStarted: started });
    });
    on(dialog, "click", "[data-verify-file]", (_ev, el) => planLanguageVerification(item.library, { item_ids: [item.id], item_keys: one, filename: el.dataset.verifyFile }, started));
    on(dialog, "click", "[data-find-subtitles]", () => showTab("find"));
    on(dialog, "click", "[data-goto-tab]", (_ev, el) => showTab(el.dataset.gotoTab));
    on(dialog, "click", "[data-timing-file]", (_ev, el) => timingDialog(item, el.dataset.timingFile, { onStarted: started }));
    on(dialog, "click", "[data-sync-file]", (_ev, el) => autoSyncDialog(item, el.dataset.syncFile, { onStarted: started }));
    on(dialog, "click", "[data-delete-file]", (_ev, el) => planSubtitleDeletion(item, el.dataset.deleteFile, started, el));
  };

  const reload = debounce(() => {
    state.page = 1;
    load();
  }, 300);

  const changeFilters = () => {
    state.page = 1;
    resetSelection();
    load();
  };

  const scan = async (el, kind) => {
    el.disabled = true;
    try {
      const result = await api.post("/api/scans", { libraries: [state.lib], kind });
      toast(result.created ? `Scan job #${result.job_id} queued` : `A scan is already running (job #${result.job_id})`, "success");
      navigate(`/jobs/${result.job_id}`);
    } catch (error) {
      toast(error.message, "danger");
    } finally {
      el.disabled = false;
    }
  };

  const onSlash = (ev) => {
    if (ev.key !== "/" || ev.ctrlKey || ev.metaKey || ev.altKey || document.querySelector("dialog[open]")) return;
    if (ev.target.closest("input, select, textarea, [contenteditable]")) return;
    ev.preventDefault();
    searchInput.focus();
  };
  document.addEventListener("keydown", onSlash);

  const offs = [
    () => document.removeEventListener("keydown", onSlash),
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
      changeFilters();
    }),
    on(root, "click", "[data-order]", () => {
      state.order = state.order === "asc" ? "desc" : "asc";
      renderOrder();
      load();
    }),
    on(root, "click", "[data-filters-toggle]", (_ev, el) => {
      panelOpen = !panelOpen;
      $("[data-filter-panel]", root).hidden = !panelOpen;
      el.setAttribute("aria-expanded", String(panelOpen));
      writePref(PANEL_PREF, panelOpen ? "open" : "closed");
    }),
    on(root, "click", "[data-cat]", (_ev, el) => {
      const c = el.dataset.cat;
      state.categories = state.categories.includes(c) ? state.categories.filter((x) => x !== c) : [...state.categories, c];
      changeFilters();
    }),
    on(root, "click", "[data-quick]", (_ev, el) => {
      const key = el.dataset.quick;
      state[key] = !state[key];
      changeFilters();
    }),
    on(root, "click", "[data-remove-filter]", async (_ev, el) => {
      const [kind, value] = el.dataset.removeFilter.split(":");
      if (kind === "q") state.q = "";
      else if (kind === "quick") state[value] = false;
      else if (kind === "cat") state.categories = state.categories.filter((c) => c !== value);
      else if (kind === "season") {
        state.season = "";
        $("[data-season]", root).value = "";
      } else if (kind === "show") {
        state.show = "";
        $("[data-show]", root).value = "";
        await loadSeasons().catch(() => {});
      }
      changeFilters();
      $("[data-search]", root).focus({ preventScroll: true });
    }),
    on(root, "click", "[data-clear-filters]", async () => {
      state.q = "";
      state.categories = [];
      for (const [key] of QUICK_FILTERS) state[key] = false;
      const hadShow = Boolean(state.show);
      state.show = "";
      state.season = "";
      $("[data-show]", root).value = "";
      if (hadShow) await loadSeasons().catch(() => {});
      $("[data-season]", root).value = "";
      changeFilters();
      searchInput.focus({ preventScroll: true });
    }),
    on(root, "click", "[data-page]", (_ev, el) => {
      state.page = Number(el.dataset.page);
      load();
      root.scrollIntoView?.({ block: "start" });
      window.scrollTo({ top: 0 });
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
      state.selected.clear();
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
    on(root, "click", "[data-retry]", () => load()),
    on(root, "click", "[data-open]", (_ev, el) => openDetail(Number(el.dataset.open))),
    on(root, "click", "[data-row-tab]", (_ev, el) => openDetail(Number(el.dataset.id), el.dataset.rowTab)),
    on(root, "click", "[data-row-extract]", (_ev, el) => {
      const id = Number(el.dataset.rowExtract);
      planExtraction(state.lib, { item_ids: [id], item_keys: keysFor([id]) }, started);
    }),
    on(root, "click", "[data-row-translate]", (_ev, el) => {
      const id = Number(el.dataset.rowTranslate);
      const item = listing.items.find((it) => it.id === id);
      batchTranslateDialog({ library: state.lib, selection: { label: `1 item — ${item ? item.display_name : `#${id}`}`, body: { item_ids: [id], item_keys: keysFor([id]) } }, settings, onStarted: started });
    }),
    on(root, "click", "[data-bulk-translate]", () => {
      batchTranslateDialog({ library: state.lib, selection: selectionPayload(), settings, onStarted: started });
    }),
    on(root, "click", "[data-bulk-extract]", () => {
      planExtraction(state.lib, selectionPayload().body, started);
    }),
    on(root, "click", "[data-bulk-extract-ptbr]", () => {
      planExtraction(state.lib, { ...selectionPayload().body, language: "pt-BR" }, started);
    }),
    on(root, "click", "[data-bulk-verify-language]", () => {
      planLanguageVerification(state.lib, selectionPayload().body, started);
    }),
    on(root, "click", "[data-bulk-sync]", () => {
      autoSyncBatchDialog({ library: state.lib, selection: selectionPayload(), onStarted: started });
    }),
    on(root, "click", "[data-bulk-find]", () => {
      providerBatchDialog({ library: state.lib, selection: selectionPayload(), mode: "search", onStarted: started });
    }),
    on(root, "click", "[data-bulk-download]", () => {
      providerBatchDialog({ library: state.lib, selection: selectionPayload(), mode: "download", onStarted: started });
    }),
    on(root, "click", "[data-bulk-discover]", async () => {
      const selection = selectionPayload();
      const ok = await confirmDialog({
        title: "Discover embedded subtitles?",
        body: html`<p><strong>Scope:</strong> ${selection.label}</p>
          <p class="small">ffprobe reads the videos of this scope only (read-only). Nothing is written and no provider or OpenAI request is made.</p>`,
        confirmLabel: "Start discovery", iconName: "search",
      });
      if (!ok) return;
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
      }
    }),
    on(root, "click", "[data-scan]", (_ev, el) => scan(el, el.dataset.scan)),
    on(root, "click", "[data-scan-empty]", (_ev, el) => scan(el, el.dataset.scanEmpty)),
  ];

  renderOrder();
  await loadShows().catch(() => {});
  await loadSeasons().catch(() => {});
  await load();
  return () => {
    stopped = true;
    reload.cancel();
    if (controller) controller.abort();
    offs.forEach((off) => off());
  };
}
