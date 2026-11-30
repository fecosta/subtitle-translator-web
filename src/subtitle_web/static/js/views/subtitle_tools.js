// Find Subtitles (OpenSubtitles), timing adjustment, history/restore and the batch
// provider flows. Every write goes through a server plan and explicit confirmation.
import { api } from "../api.js";
import {
  PROVIDER_STATE, badge, callout, confirmPlan, errorBox, fmtOffset, openModal, scopeText,
  tierBadge, timingPreviewTable, toast,
} from "../components.js";
import { $, debounce, fmtDate, fmtInt, html, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";

const LANGS = [["pt-BR", "Brazilian Portuguese (PT-BR)"], ["en", "English"]];

function flags(c) {
  const out = [];
  if (c.hash_match) out.push(badge("moviehash", "success", "The provider reports a moviehash match with the local video file"));
  if (c.hearing_impaired) out.push(badge("SDH", "violet", "Hearing impaired"));
  if (c.forced) out.push(badge("forced", "warning", "Foreign parts only: not a full subtitle"));
  if (c.ai_translated) out.push(badge("AI-translated", "warning", "Marked as AI-translated by the provider"));
  if (c.machine_translated) out.push(badge("machine-translated", "warning", "Marked as machine-translated by the provider"));
  if (c.from_trusted) out.push(badge("trusted uploader", "info", "Marked trusted by the provider"));
  return out;
}

function candidateRows(candidates, { recommended, allowDownload, chooser }) {
  return candidates.map((c) => {
    const feature = c.feature || {};
    const identity = [feature.parent_title || feature.title, feature.year,
      feature.season !== null && feature.season !== undefined ? `S${String(feature.season).padStart(2, "0")}E${String(feature.episode ?? "?").padStart(2, "0")}` : ""]
      .filter(Boolean).join(" · ");
    const eligible = c.tier !== "excluded";
    return html`<tr data-file="${c.file_id}" class="${c.file_id === recommended ? "selected" : ""}">
      <td>${tierBadge(c)} ${c.file_id === recommended ? badge("recommended", "success") : ""}</td>
      <td class="wrap small"><strong>${c.release || c.file_name || "—"}</strong>
        <div class="muted">${identity} · ${c.language || c.language_raw || "?"} · file ${c.file_id ?? "—"}
          ${c.fps ? ` · ${c.fps} fps` : ""} · ${c.format}</div>
        ${(c.reasons || []).map((r) => html`<div class="text-success">✓ ${r}</div>`)}
        ${(c.warnings || []).map((w) => html`<div class="text-warning">${w}</div>`)}
        ${c.excluded_reason ? html`<div class="text-danger">${c.excluded_reason}</div>` : ""}</td>
      <td class="small">${flags(c)}</td>
      <td class="num small">${c.download_count !== null ? fmtInt(c.download_count) : "—"}
        ${c.ratings ? html`<div class="muted">rating ${c.ratings}</div>` : ""}</td>
      <td class="small">${c.upload_date ? c.upload_date.slice(0, 10) : "—"}<div class="muted">${c.uploader || ""}</div></td>
      <td class="actions-cell">${eligible && chooser ? html`<button class="btn btn-xs btn-primary" data-pick-file="${c.file_id}">Choose</button>` : ""}
        ${eligible && allowDownload ? html`<button class="btn btn-xs btn-primary" data-download-file="${c.file_id}" title="Plan a download next to the video (uses 1 download from the allowance after confirmation)">${icon("download", { size: 14 })} Download…</button>
          <button class="btn btn-xs" data-save-file="${c.file_id}" title="Plan a download kept in application storage for a browser download (uses 1 download after confirmation)">Save copy…</button>` : ""}</td>
    </tr>`;
  });
}

function resultsTable(search, options) {
  if (!search) return html`<p class="muted" data-search-state>Not searched yet. Searching is free: it does not download
    anything and does not use download allowance.</p>`;
  if (search.status !== "ok") {
    return callout("danger", html`<strong>Search failed.</strong> ${search.error || ""} This does not mean that no subtitles exist.`);
  }
  const candidates = search.candidates || [];
  const eligible = candidates.filter((c) => c.tier !== "excluded");
  const excluded = candidates.filter((c) => c.tier === "excluded");
  return html`<p class="small" data-search-state>${badge(search.outcome === "match" ? "Recommended result" : search.outcome === "ambiguous" ? "Choose manually" : "No compatible result",
      search.outcome === "match" ? "success" : search.outcome === "ambiguous" ? "warning" : "muted")}
      ${search.note} <span class="muted">Searched ${fmtDate(search.searched_at)}${search.expired ? " (expired: search again)" : ""}${search.refined ? " · refined search" : ""}.</span></p>
    ${eligible.length ? html`<div class="table-wrap"><table class="table compact" data-results>
      <thead><tr><th>Match</th><th>Release</th><th>Flags</th><th class="num">Downloads</th><th>Uploaded</th><th></th></tr></thead>
      <tbody>${candidateRows(eligible, { recommended: search.recommended_file_id, ...options })}</tbody></table></div>` : ""}
    ${excluded.length ? html`<details class="small"><summary>${fmtInt(excluded.length)} result(s) not eligible</summary>
      <div class="table-wrap"><table class="table compact"><tbody>${candidateRows(excluded, { recommended: null })}</tbody></table></div></details>` : ""}
    ${search.sent ? html`<details class="small muted"><summary>What was sent to OpenSubtitles</summary>
      <code class="block">${Object.entries(search.sent).map(([k, v]) => `${k}=${v}`).join(" & ")}</code>
      ${search.identity?.moviehash_note ? html`<div>${search.identity.moviehash_note}</div>` : ""}</details>` : ""}`;
}

/** Individual search + download for one media item. */
export async function findSubtitlesDialog(item, { language, onStarted } = {}) {
  let lang = language || "pt-BR";
  let status;
  try {
    status = await api.get("/api/provider/status");
  } catch (error) {
    toast(error.message, "danger");
    return;
  }
  const modal = openModal({
    title: `Find subtitles · ${item.kind === "episode" ? `${item.show_name} ${item.episode_code || ""}` : item.title}`,
    wide: true,
    body: html`<div data-find>
      ${status.configured ? "" : callout("warning", "OpenSubtitles is not configured on the server (ST_OPENSUBTITLES_API_KEY). Searching is unavailable.")}
      <form class="toolbar" data-find-form>
        <label class="field-inline">Language <select name="language">${LANGS.map(([v, l]) => html`<option value="${v}" ${v === lang ? "selected" : ""}>${l}</option>`)}</select></label>
        <button class="btn btn-primary" type="submit" ${status.configured ? "" : "disabled"}>${icon("search")} Search OpenSubtitles</button>
        <span class="muted small">Allowance remaining: <strong data-allowance>${status.allowance.remaining ?? "unknown"}</strong></span>
        <details class="span-all" data-refine><summary class="small">Refine search</summary>
          <div class="form-grid">
            <div class="field"><label>Title</label><input name="title" maxlength="200" placeholder="Detected from the folder name"></div>
            ${item.kind === "episode" ? html`<div class="field"><label>Season</label><input name="season" type="number" min="0" value="${item.season ?? ""}"></div>
              <div class="field"><label>Episode</label><input name="episode" type="number" min="0" value="${item.episode ?? ""}"></div>`
              : html`<div class="field"><label>Year</label><input name="year" type="number" min="1870" max="2100"></div>`}
            <label class="check"><input type="checkbox" name="use_moviehash" checked><span>Use the moviehash of the local video (reads 128 KiB)</span></label>
          </div></details>
      </form>
      <div data-covered></div>
      <div data-results-area aria-live="polite"><div class="loading">Loading…</div></div>
      <p class="muted small">Searching never downloads. A download uses 1 of the OpenSubtitles download allowance and always asks for confirmation first.
        Output names are generated by the server (<code>.pt-BR.srt</code> / <code>.en.srt</code>); existing subtitles are never overwritten.</p>
    </div>`,
  });
  const area = $("[data-results-area]", modal.content);
  const covered = $("[data-covered]", modal.content);
  const form = $("[data-find-form]", modal.content);
  let current = null;

  const render = (data) => {
    current = data;
    setHTML(covered, data.covered ? callout("info", html`${data.covered}. A subtitle downloaded here is an explicit alternative;
      if the destination exists it is kept and you can save a copy for a browser download instead.`) : "");
    setHTML(area, resultsTable("search" in data ? data.search : data, { allowDownload: status.configured }));
  };
  const loadStored = async () => {
    try {
      const data = await api.get("/api/provider/search", { item_id: item.id, language: lang });
      render(data);
    } catch (error) {
      setHTML(area, errorBox(error.message));
    }
  };
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    lang = form.language.value;
    const button = $("button[type=submit]", form);
    button.disabled = true;
    setHTML(area, html`<div class="loading">Searching OpenSubtitles…</div>`);
    const refine = {};
    if (form.title.value.trim()) refine.title = form.title.value.trim();
    if (form.year && form.year.value) refine.year = Number(form.year.value);
    if (form.season && form.season.value !== "") refine.season = Number(form.season.value);
    if (form.episode && form.episode.value !== "") refine.episode = Number(form.episode.value);
    refine.use_moviehash = form.use_moviehash.checked;
    try {
      const data = await api.post("/api/provider/search", { item_id: item.id, language: lang, refine });
      render({ search: data, covered: data.covered });
    } catch (error) {
      setHTML(area, errorBox(error.message));
    } finally {
      button.disabled = false;
    }
  });
  form.language.addEventListener("change", () => {
    lang = form.language.value;
    loadStored();
  });
  const plan = async (fileId, mode) => {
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
      modal.close();
      confirmPlan(result, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
  };
  on(modal.content, "click", "[data-download-file]", (_ev, el) => plan(Number(el.dataset.downloadFile), "alongside"));
  on(modal.content, "click", "[data-save-file]", (_ev, el) => plan(Number(el.dataset.saveFile), "app"));
  await loadStored();
}

/** Pick one candidate for an item (used to revise a batch download plan). */
async function chooseCandidate(item, language) {
  const data = await api.get("/api/provider/search", { item_id: item, language });
  return new Promise((resolve) => {
    let chosen = null;
    const modal = openModal({
      title: `Choose a subtitle · ${data.item.rel_path}`,
      wide: true,
      body: html`${resultsTable(data.search, { chooser: true })}
        <div class="form-actions"><button class="btn btn-ghost" data-close>Cancel</button></div>`,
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
    body: html`<form class="form-grid" data-provider-batch>
      <p class="span-2"><strong>Scope:</strong> <span data-scope-text>${selection.label}</span></p>
      <div class="field"><label for="pb-lang">Language</label><select id="pb-lang" name="language">
        ${LANGS.map(([v, l]) => html`<option value="${v}">${l}</option>`)}</select></div>
      ${search ? html`<label class="check span-2"><input type="checkbox" name="include_covered">
          <span>Also search items that already have suitable subtitles</span></label>
        <p class="muted small span-2">A background job searches one item at a time, respecting provider rate limits.
          Nothing is downloaded and no download allowance is used.</p>`
        : html`<p class="muted small span-2">Uses the stored search results: exact file (moviehash) matches and unique
          same-release matches are selected automatically; ambiguous items are left out unless you choose a subtitle for
          them in the preview. Each download uses 1 from the OpenSubtitles allowance after confirmation.</p>`}
      <div class="form-actions span-2"><button type="button" class="btn btn-ghost" data-close>Cancel</button>
        <button class="btn btn-primary" type="submit">Preview plan</button></div></form>`,
  });
  const form = $("[data-provider-batch]", modal.content);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const language = form.language.value;
    modal.close();
    if (search) {
      try {
        const plan = await api.post("/api/plans/provider-search", {
          library, ...selection.body, language, include_covered: form.include_covered.checked,
        });
        confirmPlan(plan, { onStarted });
      } catch (error) {
        toast(error.message, "danger");
      }
      return;
    }
    downloadFlow({ library, selection, language, choices: {}, onStarted });
  });
}

async function downloadFlow({ library, selection, language, choices, onStarted }) {
  let plan;
  try {
    plan = await api.post("/api/plans/provider-download", { library, ...selection.body, language, choices });
  } catch (error) {
    toast(error.message, "danger");
    return;
  }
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
    modal.close();
    try {
      const fileId = await chooseCandidate(itemId, language);
      const next = { ...choices };
      if (fileId) next[itemId] = fileId;
      downloadFlow({ library, selection, language, choices: next, onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
  });
}

/** Constant offset timing adjustment for one external SRT. */
export function timingDialog(item, filename, { onStarted } = {}) {
  let offset = 0;
  let last = null;
  const modal = openModal({
    title: `Adjust timing · ${filename}`,
    wide: true,
    body: html`<div data-timing>
      <form class="toolbar" data-offset-form>
        <label class="field-inline" for="t-offset">Offset (ms)
          <input id="t-offset" name="offset" type="number" step="1" min="-600000" max="600000" value="0" data-offset></label>
        <div class="btn-group" role="group" aria-label="Quick adjustments">
          ${[-1000, -500, -100, 100, 500, 1000].map((d) => html`<button type="button" class="btn btn-sm" data-step="${d}">${d > 0 ? "+" : "−"}${Math.abs(d) >= 1000 ? `${Math.abs(d) / 1000} s` : `${Math.abs(d)} ms`}</button>`)}
          <button type="button" class="btn btn-sm btn-ghost" data-reset>Reset</button>
        </div>
        <span class="small" data-offset-text>No change</span>
      </form>
      <p class="muted small">Positive values show subtitles later (delay); negative values show them earlier. Only the
        timestamps change; text, formatting, numbering, line endings and encoding are kept. Entries are never deleted:
        an offset that would move an entry entirely before 00:00:00,000 is refused.</p>
      <div data-preview aria-live="polite"></div>
      <div class="form-actions">
        <button class="btn btn-ghost" data-close type="button">Close</button>
        <a class="btn" data-download-adjusted aria-disabled="true">${icon("download")} Download adjusted copy</a>
        <button class="btn btn-primary" data-plan-timing type="button" disabled>${icon("play")} Replace subtitle…</button>
      </div></div>`,
  });
  const input = $("[data-offset]", modal.content);
  const preview = $("[data-preview]", modal.content);
  const planButton = $("[data-plan-timing]", modal.content);
  const download = $("[data-download-adjusted]", modal.content);
  const offsetText = $("[data-offset-text]", modal.content);

  const refresh = debounce(async () => {
    const requested = offset;
    try {
      const data = await api.post("/api/subtitles/timing/preview", { item_id: item.id, filename, offset_ms: requested });
      if (requested !== offset) return;
      last = data;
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
        ${data.offset_ms === 0 ? callout("info", "The offset is zero: nothing would change.") : ""}
        ${timingPreviewTable(data)}`);
    } catch (error) {
      if (requested === offset) setHTML(preview, errorBox(error.message));
      planButton.disabled = true;
    }
  }, 250);

  const setOffset = (value) => {
    offset = Math.max(-600000, Math.min(600000, Math.round(Number(value) || 0)));
    input.value = String(offset);
    offsetText.textContent = offset === 0 ? "No change" : `${fmtOffset(offset)} (${offset > 0 ? "later" : "earlier"})`;
    planButton.disabled = true;
    refresh();
  };
  input.addEventListener("input", () => setOffset(input.value));
  on(modal.content, "click", "[data-step]", (_ev, el) => setOffset(offset + Number(el.dataset.step)));
  on(modal.content, "click", "[data-reset]", () => setOffset(0));
  planButton.addEventListener("click", async () => {
    planButton.disabled = true;
    try {
      const plan = await api.post("/api/plans/timing", { item_id: item.id, filename, offset_ms: offset });
      modal.close();
      confirmPlan(plan, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
      planButton.disabled = false;
    }
  });
  setOffset(0);
  return modal;
}

const OP_TONE = { completed: "success", failed: "danger", cancelled: "muted", recovery_needed: "warning", pending: "info", backing_up: "info", publishing: "info" };

/** Timing/restore history and verified backups of an item, with restore. */
export async function historyDialog(item, { onStarted } = {}) {
  let data;
  try {
    data = await api.get(`/api/library/items/${item.id}/subtitle-history`);
  } catch (error) {
    toast(error.message, "danger");
    return;
  }
  const modal = openModal({
    title: `Subtitle history · ${item.display_name}`,
    wide: true,
    body: html`<h3 class="subhead">Operations</h3>
      ${data.operations.length ? html`<div class="table-wrap"><table class="table compact"><thead><tr><th>When</th><th>Subtitle</th><th>Operation</th><th>Status</th><th>Job</th></tr></thead>
        <tbody>${data.operations.map((op) => html`<tr><td class="small">${fmtDate(op.created_at)}</td><td class="small"><code>${op.filename}</code></td>
          <td class="small">${op.kind === "timing_adjust" ? `Timing ${fmtOffset(op.offset_ms)}` : `Restore ${op.source_backup_id ? op.source_backup_id.slice(0, 8) : ""}`}</td>
          <td>${badge(op.status.replace("_", " "), OP_TONE[op.status] || "muted")}${op.message ? html`<div class="muted small">${op.message}</div>` : ""}</td>
          <td>${op.job_id ? html`<a href="#/jobs/${op.job_id}">#${op.job_id}</a>` : "—"}</td></tr>`)}</tbody></table></div>`
        : html`<p class="muted">No timing adjustments or restorations yet.</p>`}
      <h3 class="subhead">Backups (application storage)</h3>
      ${data.backups.length ? html`<div class="table-wrap"><table class="table compact" data-backups><thead><tr><th>Taken</th><th>Subtitle</th><th>Reason</th><th class="num">Size</th><th></th></tr></thead>
        <tbody>${data.backups.map((b) => html`<tr><td class="small">${fmtDate(b.created_at)}</td><td class="small"><code>${b.filename}</code></td>
          <td class="small">${b.reason}${b.verified ? "" : badge("unverified", "warning")}</td><td class="num small">${fmtInt(b.size)} B</td>
          <td class="actions-cell"><a class="btn btn-xs" href="/api/backups/${b.backup_id}/download" download>${icon("download", { size: 14 })}</a>
            <button class="btn btn-xs" data-restore="${b.backup_id}" data-file="${b.filename}">Restore…</button></td></tr>`)}</tbody></table></div>`
        : html`<p class="muted">No backups yet. A backup is created and verified before every replacement; backups are never deleted automatically.</p>`}`,
  });
  on(modal.content, "click", "[data-restore]", async (_ev, el) => {
    try {
      const plan = await api.post("/api/plans/restore", { item_id: item.id, filename: el.dataset.file, backup_id: el.dataset.restore });
      modal.close();
      confirmPlan(plan, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
  });
}

export function providerStateText(state) {
  return PROVIDER_STATE[state] || "";
}

export { scopeText };
