import { api } from "../api.js";
import {
  COVERAGE, badge, bindTabs, callout, coverageBadge, emptyState, errorBox, languageReview, loadingState, modelOptions, modelPriceHint,
  pageHeader, planSummary, progressBar, statusBadge, tabList, tabPanel, toast,
} from "../components.js";
import { $, $all, debounce, fmtDuration, fmtInt, fmtUSD, html, on, randomKey, setHTML } from "../dom.js";
import { icon } from "../icons.js";

const TERMINAL = new Set(["completed", "partially_completed", "failed", "cancelled"]);
// Coverage states where a new translation is normally unnecessary or needs a decision.
const COVERED = new Set(["PT_BR", "PT_BR_PARTIAL", "PT_BR_SPECIALIZED", "GENERIC_PT", "AMBIGUOUS"]);

function stepTitle(number, title, extra = "") {
  return html`<header class="card-header"><h2><span class="step-num" aria-hidden="true">${number}</span>${title}</h2>${extra}</header>`;
}

function progressPanel(job) {
  const item = job.items?.[0];
  const validation = item?.validation;
  const done = job.batches_done;
  const total = job.batches_total || item?.batches_total;
  return html`<section class="card" aria-live="polite">
    <header class="card-header"><h2>${statusBadge(job.status)} Job #${job.id}</h2>
      <a class="btn btn-sm btn-ghost" href="#/jobs/${job.id}">Job details ${icon("chevronRight", { size: 16 })}</a></header>
    <div class="card-body stack-sm">
      <p class="wrap small">${job.title}</p>
      <div class="progress-inline">${progressBar(done, total, { label: "Translation progress", indeterminate: job.status === "running" && !total,
        tone: job.status === "completed" ? "success" : job.status === "failed" ? "danger" : "" })}
        <span>${fmtInt(done)} / ${fmtInt(total)} batches</span></div>
      <div class="stat-row">
        <div class="stat"><span>Tokens in / out</span><strong>${fmtInt(job.input_tokens)} / ${fmtInt(job.output_tokens)}</strong></div>
        <div class="stat"><span>Estimated cost</span><strong>${fmtUSD(job.cost_usd)}${job.cost_unknown ? "*" : ""}</strong><small>estimate, not billing</small></div>
        <div class="stat"><span>Duration</span><strong>${fmtDuration(job.duration_seconds)}</strong></div>
      </div>
      ${job.uncertain_requests ? callout("warning", `${job.uncertain_requests} request(s) ended without a confirmed result; their cost is unknown.`) : ""}
      ${job.error ? callout(job.status === "interrupted" ? "warning" : "danger", job.error) : ""}
      ${item && item.reason && TERMINAL.has(job.status) ? html`<p class="small">${item.status === "done" ? icon("checkCircle", { size: 16, className: "text-success" }) : ""} ${item.reason}</p>` : ""}
      ${validation ? html`<div class="validation ${validation.passed ? "ok" : "bad"}" role="status">
          <strong>${icon(validation.passed ? "checkCircle" : "xCircle", { size: 16 })} Validation ${validation.passed ? "passed" : "failed"}</strong>
          <span>${validation.message}</span></div>` : ""}
    </div>
    <footer class="card-footer">
      ${item?.downloadable ? html`<a class="btn btn-primary" href="/api/jobs/${job.id}/items/${item.id}/download">${icon("download", { size: 16 })} Download ${item.output_name}</a>` : ""}
      ${item?.downloadable && item.output_mode === "alongside" ? html`<span class="muted small">Saved next to the source as <code>${item.output_name}</code>.</span>` : ""}
      <span class="spacer"></span>
      ${TERMINAL.has(job.status) ? html`<a class="btn" href="#/translate">${icon("plus", { size: 16 })} New translation</a>` : ""}
    </footer></section>`;
}

function chosenBlock(source) {
  if (!source) return "";
  const covered = source.coverage && COVERED.has(source.coverage);
  return html`<div class="chosen">${icon("checkCircle")}<div><strong>${source.label}</strong>
      <div class="muted small">${source.detail || ""}</div>
      ${source.coverage ? html`<div class="row small">${coverageBadge(source.coverage, source.coverageReason)}<span class="muted">${source.coverageReason || ""}</span></div>` : ""}</div></div>
    ${covered ? callout("warning", html`<strong>${COVERAGE[source.coverage]?.label || "Existing subtitles"}.</strong> This item already has
      Portuguese subtitles or needs a review, so a new translation is normally unnecessary. The preview explains why and
      offers an explicit, paid override.`) : ""}`;
}

export async function translateView(root, params, ctx) {
  const settings = await ctx.settings();
  const libraries = settings.libraries;
  const d = settings.defaults;
  const state = {
    source: null, // {type:'library', item_id, filename, label, coverage} | {type:'upload', upload_id, label}
    plan: null,
    request: null, // the body of the last preview, reused for an explicit override
    idempotencyKey: null,
  };
  let timer = null;
  let stopped = false;
  ctx.setCrumbs([{ label: "Translate" }]);

  setHTML(root, html`${pageHeader({
      title: "Translate",
      description: "Translate one SRT file with the CLI engine. The preview is free; nothing is sent to OpenAI until you confirm.",
      actions: html`${badge("Paid · OpenAI (estimates shown first)", "warning")}`,
    })}
    <div class="translate-grid">
      <div class="stack">
        <section class="card" aria-labelledby="t-source-title">
          <header class="card-header"><h2 id="t-source-title"><span class="step-num" aria-hidden="true">1</span>Source subtitle</h2>
            ${tabList({ id: "src", label: "Source type", active: "library", attr: "data-src-tab",
              tabs: [{ key: "library", label: "From library", icon: "library" }, { key: "upload", label: "Upload SRT", icon: "upload" }] })}</header>
          <div class="card-body">
            ${tabPanel("src", "library", "library", html`<div class="field-row">
                <select data-pick-lib aria-label="Library">${libraries.map((l) => html`<option value="${l.key}">${l.label}</option>`)}</select>
                <label class="search grow">${icon("search", { size: 16 })}<span class="visually-hidden">Search subtitles</span>
                  <input type="search" data-pick-q placeholder="Search subtitle files in the inventory"></label>
              </div>
              <div class="pick-list" data-pick-list role="listbox" aria-label="Subtitle files">${loadingState()}</div>`)}
            ${tabPanel("src", "upload", "library", html`<label class="dropzone" data-drop>
                ${icon("upload", { size: 28 })}
                <span>Drop an <code>.srt</code> file here or <u>choose a file</u></span>
                <small class="muted">Max ${settings.limits.max_upload_mb} MB · stored in the application data folder</small>
                <input type="file" accept=".srt" data-file class="visually-hidden">
              </label>`)}
            <div data-chosen aria-live="polite"></div>
          </div>
        </section>
        <section class="card" aria-labelledby="t-settings-title">
          <header class="card-header"><h2 id="t-settings-title"><span class="step-num" aria-hidden="true">2</span>Translation settings</h2></header>
          <form class="card-body form-grid" data-settings>
            <div class="field"><label for="t-from">Source language</label><select id="t-from" name="source_lang">
              ${settings.languages.map((l) => html`<option value="${l.code}" ${l.code === d.source_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
            <div class="field"><label for="t-to">Target language</label><select id="t-to" name="target_lang">
              ${settings.languages.map((l) => html`<option value="${l.code}" ${l.code === d.target_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
            <div class="field"><label for="t-model">Model</label><select id="t-model" name="model" data-model-select>
              ${modelOptions(settings.models, d.model)}</select>
              ${modelPriceHint(settings.models, d.model)}</div>
            <div class="field"><label for="t-batch">Batch size</label>
              <input id="t-batch" name="batch_size" type="number" min="1" max="${settings.max_batch_size}" value="${d.batch_size}" required>
              <small>Subtitle entries per OpenAI request.</small></div>
            <div class="field"><label for="t-budget">Estimated spending ceiling (USD)</label>
              <input id="t-budget" name="budget" type="number" min="0.01" step="0.01" value="${d.budget_usd ?? ""}" placeholder="No ceiling">
              <small>Local estimate checked before each batch; not an OpenAI billing cap.</small></div>
            <fieldset class="field"><legend>Destination</legend>
              <div class="choice-list">
                <label class="choice"><input type="radio" name="destination" value="alongside" checked>
                  <span><span class="choice-title">Save next to the source</span><span class="muted xsmall">Writes a new file; existing subtitles are never overwritten.</span></span></label>
                <label class="choice"><input type="radio" name="destination" value="download_only">
                  <span><span class="choice-title">Download only</span><span class="muted xsmall">Kept in application storage for a browser download.</span></span></label>
              </div></fieldset>
            <div class="form-actions span-2">
              <span class="cost-note">${icon("info", { size: 14 })} The preview makes no API calls.</span><span class="spacer"></span>
              <button class="btn btn-primary" type="submit" data-preview disabled>${icon("eye", { size: 16 })} Preview plan</button></div>
          </form>
        </section>
      </div>
      <div class="review-col" data-right>
        <section class="card">${stepTitle(3, "Review")}
          ${emptyState("Nothing to review yet", html`Choose a subtitle and press <strong>Preview plan</strong> to see the entries, batches,
            estimated tokens and cost, existing coverage and the output file name — without calling the API.`, "", "eye")}</section>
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
    setHTML(chosen, chosenBlock(source));
  };

  const renderPicks = (items) => {
    const list = $("[data-pick-list]", root);
    if (!items.length) {
      setHTML(list, emptyState("No subtitle files found", "Scan the library first, change the search, or upload a file.", "", "file"));
      return;
    }
    setHTML(list, items.map((s) => html`<button type="button" class="pick" role="option" aria-selected="false" data-pick
      data-item="${s.item_id}" data-file="${s.filename}" data-label="${s.filename}" data-detail="${s.rel_path}"
      data-coverage="${s.coverage_status || ""}" data-coverage-reason="${s.coverage_reason || ""}">
      <span class="pick-title">${s.filename}</span>
      <span class="muted xsmall">${s.rel_path}</span>
      <span class="row">${badge(s.language_tag || "unlabeled", s.is_english ? "info" : "muted")}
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
    setHTML(chosen, loadingState(`Uploading ${file.name}…`));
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
    const entry = plan.entries[0];
    setHTML(right, html`<section class="card">${stepTitle(3, "Review", badge("Dry run · no API calls", "info"))}
      <div class="card-body">
      ${planSummary(plan)}
      ${!plan.executable && plan.override_available ? html`<div class="override-offer" data-override-offer>
        <p class="small"><strong>Not translated</strong> because target-language subtitles already exist. Translating again is
          normally unnecessary and costs money. To do it anyway, create a separate plan that records this
          decision; it must be confirmed explicitly and is re-checked before any request.</p>
        <button class="btn" type="button" data-override>${icon("translate", { size: 16 })} Retranslate anyway…</button></div>` : ""}
      ${languageReview(plan)}
      ${plan.executable ? html`<form data-go class="confirm-form">
        ${plan.language_review ? html`<label class="check override-ack"><input type="checkbox" name="language_ack" required>
          <span><strong>Language not confirmed.</strong> I reviewed the warning and still want to translate this subtitle.</span></label>` : ""}
        ${plan.override ? html`<label class="check override-ack"><input type="checkbox" name="override_ack" required>
          <span><strong>Retranslate anyway.</strong> This item already has target-language subtitles
          (${plan.override.reason}). I want a new paid translation regardless.</span></label>` : ""}
        <label class="check"><input type="checkbox" name="ack" required>
          <span>Translate <strong>${entry.label}</strong> into <code>${entry.output_name}</code>
          (${entry.output_mode === "alongside" ? "saved next to the source" : "download only"}).
          Estimated cost <strong>${fmtUSD(plan.totals.est_cost_usd)}</strong> (an estimate, not OpenAI billing). This calls the OpenAI API.</span></label>
        <div class="form-actions"><button class="btn btn-primary" type="submit">${icon("play", { size: 16 })} Confirm translation</button></div>
      </form>` : ""}</div></section>`);
    right.scrollIntoView({ block: "nearest" });
  };

  const offs = [
    bindTabs(root),
    on(root, "input", "[data-pick-q]", searchPicks),
    on(root, "change", "[data-pick-lib]", searchPicks),
    on(root, "click", "[data-pick]", (_ev, el) => {
      for (const p of $all("[data-pick]", root)) p.setAttribute("aria-selected", String(p === el));
      setSource({ type: "library", item_id: Number(el.dataset.item), filename: el.dataset.file,
                  label: el.dataset.label, detail: el.dataset.detail,
                  coverage: el.dataset.coverage || null, coverageReason: el.dataset.coverageReason || "" });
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
      setHTML(right, html`<section class="card">${stepTitle(3, "Review")}${loadingState("Building the plan…")}</section>`);
      try {
        showPlan(await api.post("/api/plans/translation", state.request));
      } catch (error) {
        setHTML(right, html`<section class="card">${stepTitle(3, "Review")}<div class="card-body">${errorBox(error.message)}</div></section>`);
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
      const button = el.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        const result = await api.post("/api/jobs", {
          plan_id: state.plan.id, plan_hash: state.plan.plan_hash, confirm: true,
          idempotency_key: state.idempotencyKey,
          override_confirmed: Boolean(state.plan.override && el.elements.override_ack?.checked),
          language_acknowledged: Boolean(state.plan.language_review && el.elements.language_ack?.checked),
        });
        history.replaceState(null, "", `#/translate?job=${result.job.id}`);
        toast(result.created ? `Translation job #${result.job.id} started` : `Job #${result.job.id} already exists`, "success");
        watchJob(result.job.id);
      } catch (error) {
        button.disabled = false;
        const box = document.createElement("div");
        setHTML(box, errorBox(error.message));
        el.prepend(box);
      }
    }),
  ];

  // Restore an in-progress job after refresh/reconnect (no resubmission).
  const jobParam = params.get("job");
  if (jobParam) {
    setHTML(right, html`<section class="card">${loadingState("Loading job…")}</section>`);
    watchJob(Number(jobParam));
  } else if (params.get("item") && params.get("file")) {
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
