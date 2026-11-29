import { api } from "../api.js";
import {
  badge, callout, coverageBadge, errorBox, modelOptions, modelPriceHint, planSummary, progressBar,
  statusBadge, toast,
} from "../components.js";
import { $, debounce, fmtDuration, fmtInt, fmtUSD, html, on, randomKey, setHTML } from "../dom.js";
import { icon } from "../icons.js";

const TERMINAL = new Set(["completed", "partially_completed", "failed", "cancelled"]);

function progressPanel(job) {
  const item = job.items?.[0];
  const validation = item?.validation;
  const done = job.batches_done;
  const total = job.batches_total || item?.batches_total;
  return html`<section class="card" aria-live="polite">
    <header class="card-header"><h2>Job #${job.id}</h2>${statusBadge(job.status)}</header>
    <p class="wrap">${job.title}</p>
    ${progressBar(done, total, { label: "Translation progress", indeterminate: job.status === "running" && !total })}
    <div class="stat-row tight">
      <div class="stat"><span>Batches</span><strong>${fmtInt(done)} / ${fmtInt(total)}</strong></div>
      <div class="stat"><span>Tokens (in / out)</span><strong>${fmtInt(job.input_tokens)} / ${fmtInt(job.output_tokens)}</strong></div>
      <div class="stat"><span>Estimated cost</span><strong>${fmtUSD(job.cost_usd)}${job.cost_unknown ? "*" : ""}</strong></div>
      <div class="stat"><span>Duration</span><strong>${fmtDuration(job.duration_seconds)}</strong></div>
    </div>
    ${job.uncertain_requests ? callout("warning", `${job.uncertain_requests} request(s) ended without a confirmed result; their cost is unknown.`) : ""}
    ${job.error ? callout(job.status === "interrupted" ? "warning" : "danger", job.error) : ""}
    ${item && item.reason && TERMINAL.has(job.status) ? html`<p class="small">${item.status === "done" ? icon("check") : ""} ${item.reason}</p>` : ""}
    ${validation ? html`<div class="validation ${validation.passed ? "ok" : "bad"}">
        <strong>Validation: ${validation.passed ? "PASSED" : "FAILED"}</strong>
        <span>${validation.message}</span></div>` : ""}
    <div class="form-actions">
      ${item?.downloadable ? html`<a class="btn btn-primary" href="/api/jobs/${job.id}/items/${item.id}/download">${icon("download")} Download ${item.output_name}</a>` : ""}
      ${item?.downloadable && item.output_mode === "alongside" ? html`<span class="muted small">Saved next to the source as <code>${item.output_name}</code>.</span>` : ""}
      <a class="btn btn-ghost" href="#/jobs/${job.id}">Job details</a>
      ${TERMINAL.has(job.status) ? html`<a class="btn" href="#/translate">New translation</a>` : ""}
    </div></section>`;
}

export async function translateView(root, params, ctx) {
  const settings = await ctx.settings();
  const libraries = settings.libraries;
  const d = settings.defaults;
  const state = {
    source: null, // {type:'library', item_id, filename, label} | {type:'upload', upload_id, label}
    plan: null,
    request: null, // the body of the last preview, reused for an explicit override
    idempotencyKey: null,
  };
  let timer = null;
  let stopped = false;

  setHTML(root, html`<div class="page-header"><div><h1>Translate</h1>
      <p class="muted">Translate one SRT with the CLI engine. Preview first; nothing runs until you confirm.</p></div></div>
    <div class="grid grid-2 translate-grid">
      <div>
        <section class="card"><header class="card-header"><h2>1. Source subtitle</h2></header>
          <nav class="tabs small-tabs" role="tablist">
            <button class="tab" role="tab" data-src-tab="library" aria-selected="true">From library</button>
            <button class="tab" role="tab" data-src-tab="upload" aria-selected="false">Upload SRT</button>
          </nav>
          <div data-src-pane="library">
            <div class="field-row">
              <select data-pick-lib aria-label="Library">${libraries.map((l) => html`<option value="${l.key}">${l.label}</option>`)}</select>
              <div class="search grow">${icon("search")}<input type="search" data-pick-q placeholder="Search subtitles in the inventory" aria-label="Search subtitles"></div>
            </div>
            <div class="pick-list" data-pick-list role="listbox" aria-label="Subtitle files"></div>
          </div>
          <div data-src-pane="upload" hidden>
            <label class="dropzone" data-drop>
              ${icon("upload", { size: 28 })}
              <span>Drop an <code>.srt</code> file here or <u>choose a file</u></span>
              <small class="muted">Max ${settings.limits.max_upload_mb} MB · stored in the application data folder</small>
              <input type="file" accept=".srt" data-file hidden>
            </label>
          </div>
          <div data-chosen></div>
        </section>
        <section class="card"><header class="card-header"><h2>2. Settings</h2></header>
          <form class="form-grid" data-settings>
            <div class="field"><label for="t-from">Source language</label><select id="t-from" name="source_lang">
              ${settings.languages.map((l) => html`<option value="${l.code}" ${l.code === d.source_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
            <div class="field"><label for="t-to">Target language</label><select id="t-to" name="target_lang">
              ${settings.languages.map((l) => html`<option value="${l.code}" ${l.code === d.target_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
            <div class="field"><label for="t-model">Model</label><select id="t-model" name="model" data-model-select>
              ${modelOptions(settings.models, d.model)}</select>
              ${modelPriceHint(settings.models, d.model)}</div>
            <div class="field"><label for="t-batch">Batch size</label>
              <input id="t-batch" name="batch_size" type="number" min="1" max="${settings.max_batch_size}" value="${d.batch_size}" required></div>
            <div class="field"><label for="t-budget">Estimated spending ceiling (USD)</label>
              <input id="t-budget" name="budget" type="number" min="0.01" step="0.01" value="${d.budget_usd ?? ""}" placeholder="No ceiling"></div>
            <fieldset class="field"><legend>Destination</legend>
              <label class="radio"><input type="radio" name="destination" value="alongside" checked> Save next to the source</label>
              <label class="radio"><input type="radio" name="destination" value="download_only"> Download only</label>
              <small class="muted">Existing subtitles are never overwritten.</small></fieldset>
            <div class="form-actions span-2">
              <button class="btn btn-primary" type="submit" data-preview disabled>${icon("search")} Preview (dry run)</button></div>
          </form>
        </section>
      </div>
      <div data-right>
        <section class="card muted-card">${callout("info", html`Choose a subtitle and press <strong>Preview</strong> to see
          the subtitle count, batches, token and cost estimates, and the output filename — without calling the API.`)}</section>
      </div>
    </div>`);

  const right = $("[data-right]", root);
  const chosen = $("[data-chosen]", root);
  const form = $("[data-settings]", root);
  const previewButton = $("[data-preview]", root);

  const setSource = (source) => {
    state.source = source;
    state.plan = null;
    previewButton.disabled = !source;
    const upload = source?.type === "upload";
    form.destination[0].disabled = upload;
    if (upload) form.destination[1].checked = true;
    setHTML(chosen, source ? html`<div class="chosen">${icon("check")} <div><strong>${source.label}</strong>
      <div class="muted small">${source.detail || ""}</div></div></div>` : "");
  };

  const renderPicks = (items) => {
    const list = $("[data-pick-list]", root);
    if (!items.length) {
      setHTML(list, html`<p class="muted small">No external subtitles found. Scan the library first, or upload a file.</p>`);
      return;
    }
    setHTML(list, items.map((s) => html`<button class="pick" role="option" data-pick
      data-item="${s.item_id}" data-file="${s.filename}" data-label="${s.filename}" data-detail="${s.rel_path}">
      <span class="pick-title">${s.filename}</span>
      <span class="muted small">${s.rel_path}</span>
      <span>${badge(s.language_tag || "unlabeled", s.is_english ? "info" : "muted")}
        ${s.attributes.map((a) => badge(a, "warning"))}
        ${s.coverage_status ? coverageBadge(s.coverage_status, s.coverage_reason) : ""}</span></button>`));
  };

  const searchPicks = debounce(async () => {
    try {
      const items = await api.get("/api/library/subtitles", {
        library: $("[data-pick-lib]", root).value, q: $("[data-pick-q]", root).value, limit: 60,
      });
      if (!stopped) renderPicks(items);
    } catch (error) {
      setHTML($("[data-pick-list]", root), errorBox(error.message));
    }
  }, 250);

  const upload = async (file) => {
    if (!file) return;
    const data = new FormData();
    data.append("file", file);
    setHTML(chosen, html`<div class="loading">Uploading ${file.name}…</div>`);
    try {
      const result = await api.upload("/api/uploads", data);
      setSource({ type: "upload", upload_id: result.upload_id, label: result.filename,
                  detail: `${fmtInt(result.entries)} entries · uploaded` });
    } catch (error) {
      setHTML(chosen, errorBox(error.message));
    }
  };

  const watchJob = async (jobId) => {
    clearTimeout(timer);
    try {
      const job = await api.get(`/api/jobs/${jobId}`);
      if (stopped) return;
      setHTML(right, progressPanel(job));
      if (!TERMINAL.has(job.status) && job.status !== "paused" && job.status !== "interrupted") {
        timer = setTimeout(() => watchJob(jobId), 2000);
      }
    } catch (error) {
      if (!stopped) {
        setHTML(right, errorBox(error.message));
        timer = setTimeout(() => watchJob(jobId), 5000);
      }
    }
  };

  const showPlan = (plan) => {
    state.plan = plan;
    state.idempotencyKey = randomKey();
    setHTML(right, html`<section class="card"><header class="card-header"><h2>3. Preview</h2>
        ${badge("Dry run · no API calls", "info")}</header>
      ${planSummary(plan)}
      ${!plan.executable && plan.override_available ? html`<div class="override-offer" data-override-offer>
        <p class="small">Not translated because target-language subtitles already exist. Translating again is
          normally unnecessary and costs money. To do it anyway, create a separate plan that records this
          decision; it must be confirmed explicitly and is re-checked before any request.</p>
        <button class="btn" type="button" data-override>${icon("translate")} Retranslate anyway…</button></div>` : ""}
      ${plan.executable ? html`<form data-go class="confirm-form">
        ${plan.override ? html`<label class="check override-ack"><input type="checkbox" name="override_ack" required>
          <span><strong>Retranslate anyway.</strong> This item already has target-language subtitles
          (${plan.override.reason}). I want a new paid translation regardless.</span></label>` : ""}
        <label class="check"><input type="checkbox" name="ack" required>
          <span>Translate <strong>${plan.entries[0].label}</strong> into <code>${plan.entries[0].output_name}</code>
          (${plan.entries[0].output_mode === "alongside" ? "saved next to the source" : "download only"}).
          Estimated cost <strong>${fmtUSD(plan.totals.est_cost_usd)}</strong>. This calls the OpenAI API.</span></label>
        <div class="form-actions"><button class="btn btn-primary" type="submit">${icon("play")} Confirm translation</button></div>
      </form>` : ""}</section>`);
  };

  const offs = [
    on(root, "click", "[data-src-tab]", (_ev, el) => {
      for (const tab of root.querySelectorAll("[data-src-tab]")) tab.setAttribute("aria-selected", tab === el);
      for (const pane of root.querySelectorAll("[data-src-pane]")) pane.hidden = pane.dataset.srcPane !== el.dataset.srcTab;
    }),
    on(root, "input", "[data-pick-q]", searchPicks),
    on(root, "change", "[data-pick-lib]", searchPicks),
    on(root, "click", "[data-pick]", (_ev, el) => {
      for (const p of root.querySelectorAll("[data-pick]")) p.setAttribute("aria-selected", p === el);
      setSource({ type: "library", item_id: Number(el.dataset.item), filename: el.dataset.file,
                  label: el.dataset.label, detail: el.dataset.detail });
    }),
    on(root, "change", "[data-file]", (_ev, el) => upload(el.files[0])),
    on(root, "dragover", "[data-drop]", (ev, el) => {
      ev.preventDefault();
      el.classList.add("dragging");
    }),
    on(root, "dragleave", "[data-drop]", (_ev, el) => el.classList.remove("dragging")),
    on(root, "drop", "[data-drop]", (ev, el) => {
      ev.preventDefault();
      el.classList.remove("dragging");
      upload(ev.dataTransfer.files[0]);
    }),
    on(root, "submit", "[data-settings]", async (ev) => {
      ev.preventDefault();
      if (!state.source) return;
      previewButton.disabled = true;
      state.request = {
        source_type: state.source.type,
        item_id: state.source.item_id,
        filename: state.source.filename,
        upload_id: state.source.upload_id,
        model: form.model.value,
        source_lang: form.source_lang.value,
        target_lang: form.target_lang.value,
        batch_size: Number(form.batch_size.value),
        destination: form.destination.value,
        budget_usd: form.budget.value ? Number(form.budget.value) : null,
      };
      try {
        showPlan(await api.post("/api/plans/translation", state.request));
      } catch (error) {
        setHTML(right, errorBox(error.message));
      } finally {
        previewButton.disabled = false;
      }
    }),
    on(root, "click", "[data-override]", async (_ev, el) => {
      if (!state.request) return;
      el.disabled = true;
      try {
        showPlan(await api.post("/api/plans/translation", { ...state.request, override_existing: true }));
      } catch (error) {
        el.disabled = false;
        toast(error.message, "danger");
      }
    }),
    on(root, "submit", "[data-go]", async (ev, el) => {
      ev.preventDefault();
      const button = el.querySelector("button");
      button.disabled = true;
      try {
        const result = await api.post("/api/jobs", {
          plan_id: state.plan.id, plan_hash: state.plan.plan_hash, confirm: true,
          idempotency_key: state.idempotencyKey,
          override_confirmed: Boolean(state.plan.override && el.elements.override_ack?.checked),
        });
        history.replaceState(null, "", `#/translate?job=${result.job.id}`);
        toast(result.created ? `Translation job #${result.job.id} started` : `Job #${result.job.id} already exists`, "success");
        watchJob(result.job.id);
      } catch (error) {
        button.disabled = false;
        el.prepend(Object.assign(document.createElement("div"), { innerHTML: errorBox(error.message).value }));
      }
    }),
  ];

  // Restore an in-progress job after refresh/reconnect (no resubmission).
  const jobParam = params.get("job");
  if (jobParam) watchJob(Number(jobParam));
  else if (params.get("item") && params.get("file")) {
    $("[data-pick-lib]", root).value = params.get("lib") || libraries[0]?.key;
    setSource({ type: "library", item_id: Number(params.get("item")), filename: params.get("file"),
                label: params.get("file"), detail: "selected from the library" });
  }
  searchPicks();

  return () => {
    stopped = true;
    clearTimeout(timer);
    offs.forEach((off) => off());
  };
}
