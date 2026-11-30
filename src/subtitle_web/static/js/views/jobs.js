import { api } from "../api.js";
import {
  ITEM_STATUS, JOB_CATEGORY, JOB_TYPE, badge, callout, errorBox, jobCategoryBadge, openModal, progressBar, scopeText, statusBadge,
  toast,
} from "../components.js";
import { $, fmtDate, fmtDuration, fmtInt, fmtUSD, html, navigate, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { jobRow } from "./dashboard.js";

const FILTERS = {
  all: [],
  active: ["pending", "running", "paused"],
  interrupted: ["interrupted"],
  completed: ["completed", "partially_completed"],
  failed: ["failed", "cancelled"],
};
const LIVE = new Set(["pending", "running"]);

async function listView(root, params) {
  const filter = FILTERS[params.get("filter")] ? params.get("filter") : "all";
  const category = JOB_CATEGORY[params.get("category")] ? params.get("category") : "";
  let page = Number(params.get("page") || 1);
  const link = (f, c) => `#/jobs?filter=${f}${c ? `&category=${c}` : ""}`;
  let timer = null;
  let stopped = false;
  setHTML(root, html`<div class="page-header"><div><h1>Jobs</h1>
      <p class="muted">Background work keeps running when the browser is closed. Paid jobs never resume automatically.</p></div></div>
    <nav class="tabs" role="tablist">${Object.keys(FILTERS).map((key) => html`<a role="tab" class="tab" href="${link(key, category)}"
      aria-selected="${String(key === filter)}">${key[0].toUpperCase() + key.slice(1)}</a>`)}</nav>
    <div class="chips chips-bar" role="group" aria-label="Job category"><span class="muted small chip-label">Category:</span>
      <a class="chip" href="${link(filter, "")}" aria-pressed="${String(!category)}">All</a>
      ${Object.entries(JOB_CATEGORY).map(([key, meta]) => html`<a class="chip tone-${meta.tone}" href="${link(filter, key)}"
        data-category="${key}" title="${meta.hint}" aria-pressed="${String(key === category)}">${meta.label}</a>`)}</div>
    <section class="card"><div data-list aria-live="polite"><div class="loading">Loading…</div></div></section>
    <div class="pagination" data-pages></div>`);
  const list = $("[data-list]", root);
  const pages = $("[data-pages]", root);
  const load = async () => {
    try {
      const result = await api.get("/api/jobs", { status: FILTERS[filter], category: category || undefined, page, page_size: 25 });
      if (stopped) return;
      setHTML(list, result.jobs.length ? html`<div class="job-list">${result.jobs.map(jobRow)}</div>`
        : html`<p class="muted">No jobs in this view.</p>`);
      const total = Math.max(1, Math.ceil(result.total / 25));
      setHTML(pages, total > 1 ? html`<button class="btn btn-sm" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>Previous</button>
        <span class="muted">Page ${page} of ${total}</span>
        <button class="btn btn-sm" data-page="${page + 1}" ${page >= total ? "disabled" : ""}>Next</button>` : "");
      if (result.jobs.some((j) => LIVE.has(j.status))) timer = setTimeout(load, 3000);
    } catch (error) {
      if (!stopped) setHTML(list, errorBox(error.message));
    }
  };
  const off = on(root, "click", "[data-page]", (_ev, el) => {
    page = Number(el.dataset.page);
    clearTimeout(timer);
    load();
  });
  await load();
  return () => {
    stopped = true;
    clearTimeout(timer);
    off();
  };
}

function controls(job) {
  const labels = {
    pause: [icon("pause"), "Pause", "btn"],
    cancel: [icon("stop"), "Cancel", "btn btn-danger"],
    resume: [icon("play"), "Resume", "btn btn-primary"],
    retry: [icon("refresh"), "Retry failed items", "btn"],
  };
  return html`<div class="actions">${job.actions.map((a) => html`<button class="${labels[a][2]}" data-control="${a}">
    ${labels[a][0]} ${labels[a][1]}</button>`)}
    ${job.control ? badge(`${job.control} requested`, "warning") : ""}</div>`;
}

// Items skipped by the existing-subtitle policy carry a "COVERAGE:" reason prefix.
function coverageReason(reason) {
  if (!reason || !reason.startsWith("COVERAGE: ")) return reason || "";
  return html`${badge("Existing subtitles", "success", "Skipped by the existing-subtitle check: no OpenAI request, no cost")}
    ${reason.slice("COVERAGE: ".length)}`;
}

export function costKindBadge(job) {
  if (job.paid) return badge("Paid · OpenAI", "warning", "Uses OpenAI API requests (estimated cost)");
  return html`${badge("No cost", "success", "No OpenAI requests")} ${job.category && job.category !== "openai_paid" ? jobCategoryBadge(job) : ""}`;
}

function providerDetail(provider) {
  if (!provider) return "";
  return html`<div class="muted">OpenSubtitles file ${provider.file_id} · ${provider.tier_label || provider.tier || ""}
    ${provider.release ? ` · ${provider.release}` : ""}</div>
    ${provider.download_status ? html`<div>${badge(provider.download_status, provider.download_status === "completed" ? "success" : provider.download_status === "uncertain" ? "warning" : "muted")}
      ${provider.download_message || ""}</div>` : ""}`;
}

const UNCERTAIN = {
  provider_download: {
    title: "Acknowledge uncertain downloads",
    body: (job) => `${job.uncertain_requests || "Some"} OpenSubtitles download authorization(s) were in flight when the work stopped.
      They may have been counted against the download allowance without the file being saved. Continuing may use the allowance again.`,
    ack: "I understand that continuing may use OpenSubtitles download allowance again.",
    banner: "Uncertain downloads.",
  },
  default: {
    title: "Acknowledge uncertain paid work",
    body: (job) => `${job.uncertain_requests} OpenAI request(s) may already have been executed and billed, but their results were not
      recorded. Continuing may send the same work again.`,
    ack: "I understand the work may be repeated and billed again.",
    banner: "Uncertain paid work.",
  },
};
const uncertainText = (job) => UNCERTAIN[job.type] || UNCERTAIN.default;

function itemsTable(job) {
  const paid = job.paid;
  return html`<div class="table-wrap"><table class="table compact">
    <thead><tr><th>#</th><th>Item</th><th>Status</th><th>Details</th>
      ${paid ? html`<th class="num">Batches</th><th class="num">Tokens</th><th class="num">Cost</th>` : ""}<th></th></tr></thead>
    <tbody>${job.items.map((item) => html`<tr>
      <td class="muted">${item.seq + 1}</td>
      <td class="wrap">${item.label}${item.output_name ? html`<div class="muted small">→ <code>${item.output_name}</code></div>` : ""}</td>
      <td>${badge(item.status.replace("_", " "), ITEM_STATUS[item.status] || "muted")}</td>
      <td class="small wrap">${coverageReason(item.reason)}${providerDetail(item.provider)}
        ${item.validation ? html`<div class="${item.validation.passed ? "text-success" : "text-danger"}">Validation ${item.validation.passed ? "passed" : "failed"}: ${item.validation.message}</div>` : ""}
        ${item.uncertain_requests ? html`<div class="text-warning">${item.uncertain_requests} uncertain request(s)</div>` : ""}</td>
      ${paid ? html`<td class="num">${fmtInt(item.batches_done)}/${fmtInt(item.batches_total)}</td>
        <td class="num">${fmtInt(item.input_tokens + item.output_tokens)}</td>
        <td class="num">${item.requests ? fmtUSD(item.cost_usd) : "—"}${item.cost_unknown ? "*" : ""}</td>` : ""}
      <td>${item.downloadable ? html`<a class="btn btn-xs" href="/api/jobs/${job.id}/items/${item.id}/download" aria-label="Download ${item.output_name}">${icon("download", { size: 14 })}</a>` : ""}</td>
    </tr>`)}</tbody></table></div>`;
}

function detail(job) {
  const counts = job.item_counts;
  const progressDone = job.batches_total && job.type !== "batch_translate" ? job.batches_done : job.processed_items;
  const progressTotal = job.batches_total && job.type !== "batch_translate" ? job.batches_total : job.total_items;
  return html`<div class="page-header"><div>
      <a href="#/jobs" class="small">← All jobs</a>
      <h1>#${job.id} ${job.title}</h1>
      <p class="muted">${JOB_TYPE[job.type] || job.type} · attempt ${job.attempt} · ${costKindBadge(job)}</p></div>
      <div class="header-side">${statusBadge(job.status)}${controls(job)}</div></div>
    ${job.needs_uncertain_ack ? callout("warning", html`<strong>${uncertainText(job).banner}</strong> ${uncertainText(job).body(job)}
      Resuming will ask you to acknowledge this.`) : ""}
    ${job.params?.scope ? html`<p class="small" data-job-scope><strong>Scope:</strong> ${scopeText(job.params.scope)}</p>` : ""}
    ${job.error ? callout(job.status === "interrupted" ? "warning" : "danger", job.error) : ""}
    ${job.coverage_skips ? callout("info", html`<strong>${fmtInt(job.coverage_skips)} item(s) not translated</strong>
      because Portuguese subtitles already exist (external or embedded), need review, or could not be ruled out.
      They made no OpenAI requests and add nothing to the cost.`) : ""}
    <div class="grid grid-3">
      <section class="card"><h3>Progress</h3>
        ${progressBar(progressDone, progressTotal, { label: "Job progress", indeterminate: job.status === "running" && !progressTotal })}
        <dl class="kv small">
          <dt>Items</dt><dd>${fmtInt(job.processed_items)} / ${fmtInt(job.total_items)} processed</dd>
          ${job.batches_total && (job.type !== "batch_translate" || job.current_item) ? html`<dt>${job.type.includes("scan") ? "Videos"
            : job.type === "batch_translate" ? "Current file" : "Batches"}</dt><dd>${fmtInt(job.batches_done)} / ${fmtInt(job.batches_total)}${job.type === "batch_translate" ? " batches" : ""}</dd>` : ""}
          <dt>Current</dt><dd class="wrap">${job.current_item || "—"}</dd>
          <dt>Outcome</dt><dd>${Object.entries(counts).map(([k, v]) => badge(`${v} ${k.replace("_", " ")}`, ITEM_STATUS[k] || "muted"))}</dd>
        </dl></section>
      <section class="card"><h3>Timing</h3><dl class="kv small">
          <dt>Created</dt><dd>${fmtDate(job.created_at)}</dd>
          <dt>Started</dt><dd>${fmtDate(job.started_at)}</dd>
          <dt>Finished</dt><dd>${fmtDate(job.finished_at)}</dd>
          <dt>Execution time</dt><dd>${fmtDuration(job.duration_seconds)}</dd>
        </dl></section>
      <section class="card"><h3>${job.category === "provider_quota" ? "Provider allowance" : "Cost (estimates)"}</h3>${job.category === "provider_quota"
        ? html`<p class="small">Each completed or uncertain item may have used one OpenSubtitles download. No OpenAI requests.</p>
          ${job.quota ? html`<dl class="kv small"><dt>Downloads authorized</dt><dd>${fmtInt(job.quota.authorized)}</dd>
            <dt>Uncertain</dt><dd>${fmtInt(job.quota.uncertain)}</dd>
            <dt>Remaining (last reported)</dt><dd>${job.quota.remaining ?? "unknown"}</dd></dl>` : ""}`
        : job.paid ? html`<dl class="kv small">
          <dt>Input tokens</dt><dd>${fmtInt(job.input_tokens)}</dd>
          <dt>Output tokens</dt><dd>${fmtInt(job.output_tokens)}</dd>
          <dt>Requests</dt><dd>${fmtInt(job.requests)}</dd>
          <dt>Estimated cost</dt><dd><strong>${fmtUSD(job.cost_usd)}</strong>${job.cost_unknown ? " (some usage unpriced)" : ""}</dd>
          <dt>Uncertain</dt><dd>${job.uncertain_requests ? html`${fmtInt(job.uncertain_requests)} request(s), up to ~${fmtUSD(job.uncertain_cost_estimate_usd)}` : "none"}</dd>
          <dt>Ceiling</dt><dd>${job.budget_usd ? fmtUSD(job.budget_usd) : "none"}</dd>
        </dl><p class="muted small">Derived from usage reported by OpenAI; not billing data.</p>` : html`<p class="muted">No paid API calls.</p>`}</section>
    </div>
    <section class="card"><header class="card-header"><h2>Items</h2></header>${itemsTable(job)}</section>
    <section class="card"><header class="card-header"><h2>Log</h2></header>
      <ol class="log">${job.events.map((e) => html`<li class="log-${e.level}"><time>${fmtDate(e.ts)}</time>
        <span>${e.message}</span></li>`)}</ol></section>`;
}

async function detailView(root, jobId) {
  let timer = null;
  let stopped = false;
  let job = null;
  const load = async () => {
    try {
      job = await api.get(`/api/jobs/${jobId}`);
      if (stopped) return;
      setHTML(root, detail(job));
      if (LIVE.has(job.status) || job.control) timer = setTimeout(load, 2000);
    } catch (error) {
      if (stopped) return;
      setHTML(root, errorBox(error.message));
      if (error.status !== 404) timer = setTimeout(load, 5000);
    }
  };
  const act = async (action, body = {}) => {
    try {
      await api.post(`/api/jobs/${jobId}/${action}`, body);
      toast(`${action[0].toUpperCase() + action.slice(1)} requested`, "success");
    } catch (error) {
      if (error.status === 409 && /acknowledg/i.test(error.message)) {
        ackDialog(action);
        return;
      }
      toast(error.message, "danger");
    }
    clearTimeout(timer);
    load();
  };
  const ackDialog = (action) => {
    const text = uncertainText(job);
    const modal = openModal({
      title: text.title,
      body: html`${callout("warning", job.needs_uncertain_ack ? text.body(job) : "Confirm to continue.")}
        <form data-ack><label class="check"><input type="checkbox" required name="ack">
          <span>${text.ack}</span></label>
          <div class="form-actions"><button type="button" class="btn btn-ghost" data-close>Cancel</button>
          <button class="btn btn-primary" type="submit">${icon("play")} ${action === "retry" ? "Retry" : "Resume"}</button></div></form>`,
    });
    modal.content.querySelector("[data-ack]").addEventListener("submit", (ev) => {
      ev.preventDefault();
      modal.close();
      act(action, { acknowledge_uncertain: true });
    });
  };
  const off = on(root, "click", "[data-control]", (_ev, el) => {
    const action = el.dataset.control;
    if (action === "cancel" && !confirm("Cancel this job? Completed files and checkpoints are kept.")) return;
    if ((action === "resume" || action === "retry") && job?.needs_uncertain_ack) {
      ackDialog(action);
      return;
    }
    act(action);
  });
  await load();
  return () => {
    stopped = true;
    clearTimeout(timer);
    off();
  };
}

export async function jobsView(root, params, _ctx, parts) {
  if (parts[1]) {
    const id = Number(parts[1]);
    if (!Number.isInteger(id)) {
      navigate("/jobs");
      return () => {};
    }
    return detailView(root, id);
  }
  return listView(root, params);
}
