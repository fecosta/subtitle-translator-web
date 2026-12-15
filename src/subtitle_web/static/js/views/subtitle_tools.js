// Find Subtitles (OpenSubtitles), timing adjustment, history/restore and the batch
// provider flows. Every write goes through a server plan and explicit confirmation.
// The panels mount into any container: a media details tab or a standalone dialog.
import { api } from "../api.js";
import {
  PROVIDER_STATE, pageToken, allowanceText, badge, humanize, callout, confirmPlan, emptyState, errorBox, fmtOffset, loadingState,
  menuButton, openModal, scopeText, tierBadge, timingPreviewTable, toast,
} from "../components.js";
import { $, debounce, fmtDate, fmtInt, fmtRelative, html, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";

const LANGS = [["pt-BR", "Brazilian Portuguese (PT-BR)"], ["en", "English"]];

function flags(c) {
  const out = [];
  if (c.hash_match) out.push(badge("Moviehash", "success", "The provider reports a moviehash match with the local video file"));
  if (c.hearing_impaired) out.push(badge("SDH", "violet", "Hearing impaired"));
  if (c.forced) out.push(badge("Forced", "warning", "Foreign parts only: not a full subtitle"));
  if (c.ai_translated) out.push(badge("AI-translated", "warning", "Marked as AI-translated by the provider"));
  if (c.machine_translated) out.push(badge("Machine-translated", "warning", "Marked as machine-translated by the provider"));
  if (c.from_trusted) out.push(badge("Trusted uploader", "info", "Marked trusted by the provider"));
  return out.length ? html`<div class="track-flags">${out}</div>` : html`<span class="muted">—</span>`;
}

function identityText(c) {
  const feature = c.feature || {};
  const episode = feature.season !== null && feature.season !== undefined
    ? `S${String(feature.season).padStart(2, "0")}E${String(feature.episode ?? "?").padStart(2, "0")}` : "";
  return [feature.parent_title || feature.title, feature.year, episode].filter(Boolean).join(" · ");
}

function candidateRows(candidates, { recommended, allowDownload, chooser }) {
  return candidates.map((c) => {
    const eligible = c.tier !== "excluded";
    const isRecommended = c.file_id === recommended;
    return html`<tr data-file="${c.file_id}" class="${isRecommended ? "selected" : ""}">
      <td class="top">${tierBadge(c)}${isRecommended ? html`<div class="cell-sub">${badge("Recommended", "success", "", "badge-dot")}</div>` : ""}</td>
      <td class="top wrap" data-label="Release"><div class="cell-title">${c.release || c.file_name || "—"}</div>
        <div class="cell-sub">${identityText(c)} · ${c.language || c.language_raw || "?"} · file ${c.file_id ?? "—"}${c.fps ? ` · ${c.fps} fps` : ""} · ${c.format}</div>
        ${(c.reasons || []).length || (c.warnings || []).length || c.excluded_reason ? html`<ul class="match-reasons">
          ${(c.reasons || []).map((r) => html`<li>${icon("check", { size: 13 })}<span>${r}</span></li>`)}
          ${(c.warnings || []).map((w) => html`<li class="warn">${icon("alert", { size: 13 })}<span>${w}</span></li>`)}
          ${c.excluded_reason ? html`<li class="bad">${icon("xCircle", { size: 13 })}<span>${c.excluded_reason}</span></li>` : ""}
        </ul>` : ""}</td>
      <td class="top" data-label="Flags">${flags(c)}</td>
      <td class="num top" data-label="Downloads">${c.download_count !== null ? fmtInt(c.download_count) : "—"}
        ${c.ratings ? html`<div class="cell-sub">rating ${c.ratings}</div>` : ""}</td>
      <td class="top nowrap" data-label="Uploaded">${c.upload_date ? c.upload_date.slice(0, 10) : "—"}<div class="cell-sub">${c.uploader || ""}</div></td>
      <td class="col-actions top">${eligible && chooser ? html`<button type="button" class="btn btn-xs btn-primary" data-pick-file="${c.file_id}">Choose</button>` : ""}
        ${eligible && allowDownload ? html`<div class="track-actions">
          <button type="button" class="btn btn-xs ${isRecommended ? "btn-primary" : ""}" data-download-file="${c.file_id}"
            title="Review a download plan for a file next to the video (1 download from the allowance, only after confirmation)">${icon("download", { size: 14 })} Download…</button>
          ${menuButton({
            label: "More download options", btnClass: "btn btn-ghost btn-icon btn-xs",
            items: [{ label: "Save a copy for browser download…", icon: "archive", attrs: { "data-save-file": c.file_id },
              title: "Keep the file in application storage instead of next to the video (1 download after confirmation)" }],
          })}</div>` : ""}</td>
    </tr>`;
  });
}

const ERROR_TITLE = {
  auth_failed: ["Authentication failed", "The OpenSubtitles account was rejected. Check the server credentials; searching anonymously may still work."],
  rate_limited: ["Rate limited", "OpenSubtitles asked us to slow down. Wait a moment and search again."],
  quota_exhausted: ["Allowance exhausted", "The provider reports no downloads left until the reset time."],
  unavailable: ["OpenSubtitles unavailable", "The service did not respond. Try again later."],
  not_configured: ["Not configured", "Set ST_OPENSUBTITLES_API_KEY on the server."],
};

function errorState(kind, message) {
  const [title, hint] = ERROR_TITLE[kind] || ["Search failed", ""];
  return html`<div data-search-state="error">${callout("danger", html`<strong>${title}.</strong> ${hint}
    ${message ? html`<div class="small">${message}</div>` : ""}
    <div class="small">A failed search does not mean that no subtitles exist.</div>`)}</div>`;
}

/** Stored or fresh search result, with an explicit state for every case. */
function resultsTable(search, options) {
  if (!search) {
    return html`<div data-search-state="not_searched">${emptyState("Not searched yet",
      "Searching is free: it does not download anything and does not use download allowance.", "", "search")}</div>`;
  }
  if (search.status !== "ok") return errorState(search.error_kind, search.error);
  const candidates = search.candidates || [];
  const eligible = candidates.filter((c) => c.tier !== "excluded");
  const excluded = candidates.filter((c) => c.tier === "excluded");
  const outcome = {
    match: ["Recommended result found", "success", "checkCircle"],
    ambiguous: ["Choose a result manually", "warning", "alert"],
    none: ["No compatible result", "muted", "info"],
  }[search.outcome] || [search.outcome, "muted", "info"];
  const best = eligible.find((c) => c.file_id === search.recommended_file_id);
  return html`<div class="results-meta" data-search-state="${search.outcome}">
      ${badge(outcome[0], outcome[1], "", "badge-dot")}
      ${search.expired ? badge("Expired: search again", "warning") : ""}
      <span class="muted small">Searched ${fmtRelative(search.searched_at)} (${fmtDate(search.searched_at)})${search.refined ? " · refined search" : ""}</span>
    </div>
    ${search.note ? html`<p class="small">${search.note}</p>` : ""}
    ${best ? html`<p class="small">${icon("sparkles", { size: 14 })} <strong>Recommended:</strong> ${best.release || best.file_name}
      — ${best.tier_label || best.tier}.</p>` : ""}
    ${eligible.length ? html`<div class="table-wrap"><table class="table compact table-cards" data-results>
      <thead><tr><th>Match</th><th>Release and evidence</th><th>Flags</th><th class="num">Downloads</th><th>Uploaded</th>
        <th class="col-actions"><span class="visually-hidden">Actions</span></th></tr></thead>
      <tbody>${candidateRows(eligible, { recommended: search.recommended_file_id, ...options })}</tbody></table></div>`
      : search.outcome === "none" ? emptyState("No compatible result", "OpenSubtitles returned nothing for this item and language. Try refining the title, season or episode.", "", "inbox") : ""}
    ${excluded.length ? html`<details class="refine"><summary>${fmtInt(excluded.length)} result(s) not eligible</summary>
      <div class="table-wrap"><table class="table compact"><tbody>${candidateRows(excluded, { recommended: null })}</tbody></table></div></details>` : ""}
    ${search.sent ? html`<details class="refine"><summary>What was sent to OpenSubtitles</summary>
      <code class="block">${Object.entries(search.sent).map(([k, v]) => `${k}=${v}`).join(" & ")}</code>
      ${search.identity?.moviehash_note ? html`<p class="muted small">${search.identity.moviehash_note}</p>` : ""}</details>` : ""}`;
}

function providerStatusLine(status) {
  const allowance = status.allowance || {};
  const auth = { failed: ["Login failed", "danger"], ok: ["Logged in", "success"], not_used: ["Anonymous", "muted"], not_checked: ["Login not checked", "muted"] }[status.auth]
    || [status.auth, "muted"];
  return html`<div class="provider-state small">
    ${badge(status.configured ? "OpenSubtitles configured" : "Not configured", status.configured ? "success" : "muted", "", "badge-dot")}
    ${status.configured ? badge(auth[0], auth[1]) : ""}
    <span class="allowance" title="${allowance.updated_at ? `Last reported ${fmtDate(allowance.updated_at)}` : "The provider has not reported the allowance yet"}">
      ${icon("download", { size: 14 })} Allowance <strong data-allowance>${allowance.remaining ?? "unknown"}</strong>
      ${allowance.allowed ? html`<span>of ${fmtInt(allowance.allowed)}</span>` : ""}
      <span>· ${allowance.updated_at ? `reported ${fmtRelative(allowance.updated_at)}` : "not reported"}</span></span>
    ${status.last_error_kind === "rate_limited" ? badge("Recently rate limited", "warning", status.last_error || "") : ""}
  </div>`;
}

/**
 * Search and download for one item, mounted into ``container``. Opening it reads only
 * stored results; the provider is contacted only by an explicit Search.
 */
export async function mountFindSubtitles(container, item, { language, onStarted } = {}) {
  let lang = language || "pt-BR";
  setHTML(container, loadingState("Loading stored results…"));
  let status;
  try {
    status = await api.get("/api/provider/status");
  } catch (error) {
    setHTML(container, errorBox(error.message));
    return () => {};
  }
  setHTML(container, html`<div class="stack" data-find>
    ${providerStatusLine(status)}
    ${status.configured ? "" : callout("warning", html`<strong>OpenSubtitles is not configured</strong> on the server
      (<code>ST_OPENSUBTITLES_API_KEY</code>). Searching is unavailable; coverage and translation still work.`)}
    <form class="find-form" data-find-form>
      <div class="field"><label for="find-lang-${item.id}">Language</label><select id="find-lang-${item.id}" name="language">${LANGS.map(([v, l]) => html`<option
        value="${v}" ${v === lang ? "selected" : ""}>${l}</option>`)}</select></div>
      <button class="btn btn-primary" type="submit" ${status.configured ? "" : "disabled"}>${icon("search", { size: 16 })} Search OpenSubtitles</button>
      <span class="muted xsmall">Free · no download · no allowance used</span>
    </form>
    <details class="refine" data-refine><summary>Refine search</summary>
      <div class="form-grid">
        <div class="field"><label for="find-title-${item.id}">Title</label><input id="find-title-${item.id}" name="title" maxlength="200" placeholder="Detected from the folder name"></div>
        ${item.kind === "episode" ? html`<div class="field"><label for="find-season-${item.id}">Season</label><input id="find-season-${item.id}" name="season" type="number" min="0" value="${item.season ?? ""}"></div>
          <div class="field"><label for="find-episode-${item.id}">Episode</label><input id="find-episode-${item.id}" name="episode" type="number" min="0" value="${item.episode ?? ""}"></div>`
          : html`<div class="field"><label for="find-year-${item.id}">Year</label><input id="find-year-${item.id}" name="year" type="number" min="1870" max="2100"></div>`}
        <label class="check span-2"><input type="checkbox" name="use_moviehash" checked><span>Use the moviehash of the local video (reads 128 KiB of the file locally)</span></label>
      </div></details>
    <div data-covered></div>
    <div data-results-area aria-live="polite">${loadingState()}</div>
    <p class="muted xsmall">Downloading always shows a plan first and uses 1 of the OpenSubtitles allowance only after you confirm.
      Output names are generated by the server (<code>.pt-BR.srt</code> / <code>.en.srt</code>); existing subtitles are never overwritten.</p>
  </div>`);
  const area = $("[data-results-area]", container);
  const covered = $("[data-covered]", container);
  const form = $("[data-find-form]", container);
  const refineBox = $("[data-refine]", container);
  let current = null;

  const render = (data) => {
    current = data;
    setHTML(covered, data.covered ? callout("info", html`${data.covered}. A subtitle downloaded here is an explicit alternative;
      if the destination exists it is kept and you can save a copy for a browser download instead.`) : "");
    setHTML(area, resultsTable("search" in data ? data.search : data, { allowDownload: status.configured }));
  };
  const loadStored = async () => {
    try {
      render(await api.get("/api/provider/search", { item_id: item.id, language: lang }));
    } catch (error) {
      setHTML(area, errorBox(error.message));
    }
  };
  const field = (name) => refineBox.querySelector(`[name=${name}]`);
  const onSubmit = async (ev) => {
    ev.preventDefault();
    lang = form.language.value;
    const button = $("button[type=submit]", form);
    button.disabled = true;
    setHTML(area, html`<div data-search-state="searching">${loadingState("Searching OpenSubtitles…")}</div>`);
    const refine = { use_moviehash: field("use_moviehash").checked };
    if (field("title").value.trim()) refine.title = field("title").value.trim();
    if (field("year") && field("year").value) refine.year = Number(field("year").value);
    if (field("season") && field("season").value !== "") refine.season = Number(field("season").value);
    if (field("episode") && field("episode").value !== "") refine.episode = Number(field("episode").value);
    try {
      const data = await api.post("/api/provider/search", { item_id: item.id, language: lang, refine });
      render({ search: data, covered: data.covered });
    } catch (error) {
      setHTML(area, error.data?.provider_error ? errorState(error.data.provider_error, error.message) : errorBox(error.message));
    } finally {
      button.disabled = !status.configured;
    }
  };
  form.addEventListener("submit", onSubmit);
  form.language.addEventListener("change", () => {
    lang = form.language.value;
    loadStored();
  });
  const plan = async (fileId, mode) => {
    const page = pageToken();
    try {
      const result = await api.post("/api/plans/provider-download", {
        library: item.library,
        item_ids: [item.id],
        item_keys: { [item.id]: item.item_key },
        choices: { [item.id]: fileId },
        language: lang,
        mode,
        alternative: Boolean(current && current.covered),
      });
      if (!page.stale()) confirmPlan(result, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
  };
  const offs = [
    on(container, "click", "[data-download-file]", (_ev, el) => plan(Number(el.dataset.downloadFile), "alongside")),
    on(container, "click", "[data-save-file]", (_ev, el) => plan(Number(el.dataset.saveFile), "app")),
  ];
  await loadStored();
  return () => offs.forEach((off) => off());
}

/** Standalone dialog for the same panel (kept for callers outside media details). */
export async function findSubtitlesDialog(item, { language, onStarted } = {}) {
  const modal = openModal({
    title: "Find subtitles",
    subtitle: item.kind === "episode" ? `${item.show_name} ${item.episode_code || ""}` : item.title,
    wide: true,
  });
  const off = await mountFindSubtitles(modal.content, item, { language, onStarted });
  modal.dialog.addEventListener("close", off);
  return modal;
}

/** Pick one candidate for an item (used to revise a batch download plan). */
async function chooseCandidate(item, language) {
  const page = pageToken();
  const data = await api.get("/api/provider/search", { item_id: item, language });
  if (page.stale()) return null; // navigated away while loading: open nothing
  return new Promise((resolve) => {
    let chosen = null;
    const modal = openModal({
      title: "Choose a subtitle",
      subtitle: data.item.rel_path,
      wide: true,
      body: resultsTable(data.search, { chooser: true }),
      footer: html`<button type="button" class="btn btn-ghost" data-close>Cancel</button>`,
      onClose: () => resolve(chosen),
    });
    on(modal.content, "click", "[data-pick-file]", (_ev, el) => {
      chosen = Number(el.dataset.pickFile);
      modal.close();
    });
  });
}

/** Batch search or batch download for a library selection (with its scope). */
export function providerBatchDialog({ library, selection, mode, onStarted }) {
  const search = mode === "search";
  const modal = openModal({
    title: search ? "Find subtitles on OpenSubtitles" : "Download subtitles from OpenSubtitles",
    subtitle: search ? badge("Read-only · no allowance", "muted") : badge("Uses OpenSubtitles allowance after confirmation", "violet"),
    body: html`<form class="stack" data-provider-batch>
      <div class="callout callout-info">${icon("layers")}<div><strong>Scope:</strong> <span data-scope-text>${selection.label}</span>
        <div class="small">The server verifies this scope again when building the plan.</div></div></div>
      <div class="field"><label for="pb-lang">Language</label><select id="pb-lang" name="language">
        ${LANGS.map(([v, l]) => html`<option value="${v}">${l}</option>`)}</select></div>
      ${search ? html`<label class="check"><input type="checkbox" name="include_covered">
          <span>Also search items that already have suitable subtitles</span></label>
        <p class="muted small">A background job searches one item at a time, respecting provider rate limits.
          Nothing is downloaded and no download allowance is used.</p>`
        : html`<p class="muted small">Uses the stored search results: exact file (moviehash) matches and unique
          same-release matches are selected automatically; ambiguous items are left out unless you choose a subtitle for
          them in the preview. Each download uses 1 from the OpenSubtitles allowance, only after confirmation.</p>`}
      <div class="form-actions"><button type="button" class="btn btn-ghost" data-close>Cancel</button>
        <button class="btn btn-primary" type="submit">${icon("eye", { size: 16 })} Preview plan</button></div></form>`,
  });
  const form = $("[data-provider-batch]", modal.content);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const language = form.language.value;
    modal.close();
    if (search) {
      const page = pageToken();
      try {
        const plan = await api.post("/api/plans/provider-search", {
          library, ...selection.body, language, include_covered: form.include_covered.checked,
        });
        if (!page.stale()) confirmPlan(plan, { onStarted });
      } catch (error) {
        toast(error.message, "danger");
      }
      return;
    }
    downloadFlow({ library, selection, language, choices: {}, onStarted });
  });
}

async function downloadFlow({ library, selection, language, choices, onStarted }) {
  const page = pageToken();
  let plan;
  try {
    plan = await api.post("/api/plans/provider-download", { library, ...selection.body, language, choices });
  } catch (error) {
    toast(error.message, "danger");
    return;
  }
  if (page.stale()) return;
  const modal = confirmPlan(plan, { onStarted });
  // Let the user revise the candidate of any item before confirming.
  for (const row of modal.content.querySelectorAll("[data-entry-status]")) {
    const index = [...row.parentElement.children].indexOf(row);
    const entry = plan.entries[index];
    if (!entry || !(entry.status === "DOWNLOAD" || /choose a subtitle manually|No compatible result/i.test(entry.reason || ""))) continue;
    const cell = row.lastElementChild;
    const button = document.createElement("button");
    button.className = "btn btn-xs";
    button.type = "button";
    button.dataset.choose = String(entry.item_id);
    button.textContent = entry.status === "DOWNLOAD" ? "Change…" : "Choose…";
    cell.appendChild(button);
  }
  on(modal.content, "click", "[data-choose]", async (_ev, el) => {
    const itemId = Number(el.dataset.choose);
    const page = pageToken();
    modal.close();
    try {
      const fileId = await chooseCandidate(itemId, language);
      if (page.stale()) return; // navigated away: the chooser was closed, not cancelled
      const next = { ...choices };
      if (fileId) next[itemId] = fileId;
      downloadFlow({ library, selection, language, choices: next, onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
  });
}

const STEPS = [-1000, -500, -100, 100, 500, 1000];

function stepLabel(ms) {
  const abs = Math.abs(ms);
  return `${ms > 0 ? "+" : "−"}${abs >= 1000 ? `${abs / 1000} s` : `${abs} ms`}`;
}

/** Constant offset timing adjustment for one external SRT (read-only preview first). */
export function timingDialog(item, filename, { onStarted } = {}) {
  let offset = 0;
  const modal = openModal({
    title: "Adjust subtitle timing",
    subtitle: html`<code>${filename}</code>`,
    wide: true,
    body: html`<div class="stack" data-timing>
      <section class="offset-panel" aria-labelledby="t-offset-label">
        <div class="offset-row">
          <div class="field"><label id="t-offset-label" for="t-offset">Offset</label>
            <span class="row"><input id="t-offset" class="offset-input-field" name="offset" type="number" step="1" min="-600000" max="600000" value="0"
              data-offset aria-describedby="t-offset-help"><span class="offset-unit">milliseconds</span></span></div>
          <div class="field"><span class="field-label" id="t-quick">Quick adjustments</span>
            <div class="btn-group" role="group" aria-labelledby="t-quick">
              ${STEPS.map((d) => html`<button type="button" class="btn btn-sm" data-step="${d}"
                aria-label="${stepLabel(d)} (${d > 0 ? "later" : "earlier"})">${stepLabel(d)}</button>`)}
              <button type="button" class="btn btn-sm btn-ghost" data-reset>${icon("refresh", { size: 14 })} Reset</button>
            </div></div>
        </div>
        <p class="offset-text" data-offset-text aria-live="polite">No change</p>
        <div class="timing-legend" id="t-offset-help">
          <span>${icon("arrowRight", { size: 14 })}<span>Positive = <strong>later</strong>: use when subtitles appear before the speech.</span></span>
          <span>${icon("arrowLeft", { size: 14 })}<span>Negative = <strong>earlier</strong>: use when subtitles appear after the speech.</span></span>
        </div>
      </section>
      <p class="muted small">Only the timestamps change; text, formatting, numbering, line endings and encoding are kept.
        Entries are never deleted: an offset that would move an entry entirely before 00:00:00,000 is refused.</p>
      <div>
        <div class="section-head"><h3>Preview</h3><span class="preview-note">${icon("eye", { size: 14 })} Read-only: nothing is written</span></div>
        <div data-preview aria-live="polite"></div>
      </div>
    </div>`,
    footer: html`<p class="footer-note"><strong>Download adjusted copy</strong> saves a shifted copy to this computer and leaves the
        file on the NAS unchanged. <strong>Apply with backup</strong> replaces the NAS file after a verified backup.</p>
      <button class="btn btn-ghost" data-close type="button">Close</button>
      <a class="btn" data-download-adjusted aria-disabled="true">${icon("download", { size: 16 })} Download adjusted copy</a>
      <button class="btn btn-primary" data-plan-timing type="button" disabled>${icon("shield", { size: 16 })} Apply with backup…</button>`,
  });
  const root = modal.dialog;
  const input = $("[data-offset]", root);
  const preview = $("[data-preview]", root);
  const planButton = $("[data-plan-timing]", root);
  const download = $("[data-download-adjusted]", root);
  const offsetText = $("[data-offset-text]", root);

  const refresh = debounce(async () => {
    const requested = offset;
    try {
      const data = await api.post("/api/subtitles/timing/preview", { item_id: item.id, filename, offset_ms: requested });
      if (requested !== offset) return;
      const usable = data.ok && data.offset_ms !== 0 && !data.active_operation;
      planButton.disabled = !usable;
      if (data.ok && data.offset_ms !== 0) {
        download.href = `/api/subtitles/timing/download?${new URLSearchParams({ item_id: item.id, filename, offset_ms: requested })}`;
        download.removeAttribute("aria-disabled");
        download.setAttribute("download", filename);
      } else {
        download.removeAttribute("href");
        download.setAttribute("aria-disabled", "true");
      }
      setHTML(preview, html`<div class="stat-row">
          <div class="stat"><span>Entries</span><strong>${fmtInt(data.entries)}</strong></div>
          <div class="stat"><span>Language</span><strong>${data.language.label}</strong></div>
          <div class="stat"><span>Clamped at 0</span><strong data-stat="clamped">${fmtInt(data.clamped)}</strong></div>
          <div class="stat"><span>Would end before 0</span><strong>${fmtInt(data.before_zero)}</strong></div></div>
        ${data.blocked ? callout("danger", data.blocked) : ""}
        ${data.clamped && !data.blocked ? callout("warning", `${data.clamped} entr${data.clamped === 1 ? "y starts" : "ies start"} before 00:00:00,000 and will start at zero (end time kept).`) : ""}
        ${data.active_operation ? callout("warning", `Another operation on this subtitle is ${data.active_operation.status} (job #${data.active_operation.job_id}).`) : ""}
        ${data.offset_ms === 0 ? callout("info", "The offset is zero: nothing would change. Choose an offset to preview the result.") : ""}
        ${timingPreviewTable(data)}`);
    } catch (error) {
      if (requested === offset) setHTML(preview, errorBox(error.message));
      planButton.disabled = true;
    }
  }, 250);

  const setOffset = (value) => {
    offset = Math.max(-600000, Math.min(600000, Math.round(Number(value) || 0)));
    input.value = String(offset);
    offsetText.className = `offset-text ${offset > 0 ? "later" : offset < 0 ? "earlier" : ""}`;
    offsetText.textContent = offset === 0 ? "No change"
      : `${fmtOffset(offset)} · subtitles appear ${offset > 0 ? "later (delay)" : "earlier (advance)"}`;
    planButton.disabled = true;
    // The download link belongs to the previous offset until the new preview arrives.
    download.removeAttribute("href");
    download.setAttribute("aria-disabled", "true");
    refresh();
  };
  input.addEventListener("input", () => setOffset(input.value));
  on(root, "click", "[data-step]", (_ev, el) => setOffset(offset + Number(el.dataset.step)));
  on(root, "click", "[data-reset]", () => setOffset(0));
  planButton.addEventListener("click", async () => {
    planButton.disabled = true;
    const page = pageToken();
    try {
      const plan = await api.post("/api/plans/timing", { item_id: item.id, filename, offset_ms: offset });
      // The plan opens on top: cancelling it returns to this preview.
      if (!page.stale()) confirmPlan(plan, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
    planButton.disabled = false;
  });
  setOffset(0);
  return modal;
}

function opLabel(op) {
  if (op.kind === "timing_adjust") return `Timing ${fmtOffset(op.offset_ms)}`;
  if (op.kind === "sync_apply") {
    const scale = op.details?.scale;
    return html`Auto Sync ${fmtOffset(op.offset_ms)}${scale && Math.abs(scale - 1) > 1e-12 ? ` · ×${scale.toFixed(6)}` : ""}
      ${op.details?.reference ? html`<div class="cell-sub">${op.details.reference}</div>` : ""}`;
  }
  if (op.kind === "subtitle_delete") return "Delete subtitle";
  return `Restore ${op.source_backup_id ? op.source_backup_id.slice(0, 8) : ""}`;
}

function opBackup(op) {
  if (op.kind !== "subtitle_delete" || !op.backup_id) return "";
  return op.backup_available
    ? html`<div class="cell-sub">${badge("Verified backup", "success")} <code>${op.backup_id.slice(0, 8)}</code></div>`
    : html`<div class="cell-sub">${badge("Backup unavailable", "warning")}</div>`;
}

const OP_TONE = { completed: "success", failed: "danger", cancelled: "muted", recovery_needed: "warning", pending: "info", backing_up: "info", publishing: "info" };

/** Timing, Auto Sync, deletion and restore history and verified backups of an item, mounted into ``container``. */
export async function mountHistory(container, item, { onStarted } = {}) {
  setHTML(container, loadingState("Loading history…"));
  let data;
  try {
    data = await api.get(`/api/library/items/${item.id}/subtitle-history`);
  } catch (error) {
    setHTML(container, errorBox(error.message));
    return () => {};
  }
  setHTML(container, html`<div class="stack">
    <section><div class="section-head"><h3>Backups</h3><span class="muted xsmall">Application storage · never deleted automatically</span></div>
      ${data.backups.length ? html`<div class="table-wrap"><table class="table compact table-cards" data-backups><thead><tr><th>Taken</th><th>Subtitle</th><th>Reason</th>
        <th class="num">Size</th><th class="col-actions"><span class="visually-hidden">Actions</span></th></tr></thead>
        <tbody>${data.backups.map((b) => html`<tr><td class="nowrap">${fmtDate(b.created_at)}<div class="cell-sub">${fmtRelative(b.created_at)}</div></td>
          <td data-label="Subtitle"><span class="file-name">${b.filename}</span></td>
          <td data-label="Reason">${b.reason} ${b.verified ? badge("Verified", "success") : badge("Unverified", "warning")}</td>
          <td class="num" data-label="Size">${fmtInt(b.size)} B</td>
          <td class="col-actions"><div class="track-actions">
            <a class="btn btn-xs btn-ghost" href="/api/backups/${b.backup_id}/download" download aria-label="Download backup of ${b.filename} from ${fmtDate(b.created_at)}"
              title="Download this backup">${icon("download", { size: 14 })}</a>
            <button type="button" class="btn btn-xs" data-restore="${b.backup_id}" data-file="${b.filename}">${icon("history", { size: 14 })} Restore…</button></div></td></tr>`)}</tbody></table></div>`
        : emptyState("No backups yet", "A backup is created and verified before every replacement of a subtitle file.", "", "archive")}</section>
    <section><div class="section-head"><h3>Operations</h3></div>
      ${data.operations.length ? html`<div class="table-wrap"><table class="table compact table-cards"><thead><tr><th>When</th><th>Subtitle</th><th>Operation</th><th>Status</th><th>Job</th></tr></thead>
        <tbody>${data.operations.map((op) => html`<tr><td class="nowrap">${fmtDate(op.created_at)}</td><td data-label="Subtitle"><span class="file-name">${op.filename}</span></td>
          <td data-label="Operation">${opLabel(op)}${opBackup(op)}
            ${op.kind === "subtitle_delete" && op.status === "completed" && op.backup_available ? html`<div><button type="button" class="btn btn-xs" data-restore="${op.backup_id}" data-file="${op.filename}">${icon("history", { size: 14 })} Restore…</button></div>` : ""}</td>
          <td data-label="Status">${badge(humanize(op.status), OP_TONE[op.status] || "muted", "", "badge-dot")}${op.message ? html`<div class="cell-sub">${op.message}</div>` : ""}</td>
          <td data-label="Job">${op.job_id ? html`<a href="#/jobs/${op.job_id}">#${op.job_id}</a>` : "—"}</td></tr>`)}</tbody></table></div>`
        : html`<p class="empty-inline">No timing adjustments, Auto Sync applications, deletions or restorations yet.</p>`}</section>
  </div>`);
  const off = on(container, "click", "[data-restore]", async (_ev, el) => {
    el.disabled = true;
    const page = pageToken();
    try {
      const plan = await api.post("/api/plans/restore", { item_id: item.id, filename: el.dataset.file, backup_id: el.dataset.restore });
      if (!page.stale()) confirmPlan(plan, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
    el.disabled = false;
  });
  return off;
}

/** Standalone history dialog. */
export async function historyDialog(item, { onStarted } = {}) {
  const modal = openModal({ title: "Subtitle history", subtitle: item.display_name, wide: true });
  const off = await mountHistory(modal.content, item, { onStarted });
  modal.dialog.addEventListener("close", off);
  return modal;
}

export function providerStateText(state) {
  return PROVIDER_STATE[state] || "";
}

export { allowanceText, scopeText };
