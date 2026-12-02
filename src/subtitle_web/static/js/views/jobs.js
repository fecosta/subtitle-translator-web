import { api } from "../api.js";
import {
  ITEM_STATUS, JOB_CATEGORY, JOB_TYPE, badge, humanize, bindTabs, callout, confirmDialog, emptyState, errorBox, jobCategoryBadge,
  openModal, pageHeader, pager, progressBar, scopeText, skeletonRows, statusBadge, tabList, tabPanel, toast,
} from "../components.js";
import { $, fmtDate, fmtDuration, fmtInt, fmtRelative, fmtUSD, html, navigate, on, percent, rerender, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { OUTCOME, mountSyncReview } from "./auto_sync.js";

const FILTERS = {
  all: { label: "All jobs", statuses: [], icon: "jobs" },
  active: { label: "Active", statuses: ["pending", "running", "paused"], icon: "play" },
  interrupted: { label: "Interrupted", statuses: ["interrupted"], icon: "alert" },
  completed: { label: "Completed", statuses: ["completed", "partially_completed"], icon: "checkCircle" },
  failed: { label: "Failed / cancelled", statuses: ["failed", "cancelled"], icon: "xCircle" },
};
const LIVE = new Set(["pending", "running"]);
const PAGE_SIZE = 25;

function jobProgress(job) {
  const total = job.batches_total || job.total_items;
  const done = job.batches_total ? job.batches_done : job.processed_items;
  return { done, total };
}

/** Cost or provider usage of a listed job (list rows carry no per-item detail). */
function usageCell(job) {
  if (job.paid) {
    return html`<span class="nums" title="Estimated from recorded OpenAI usage; not billing data">${fmtUSD(job.cost_usd)}${job.cost_unknown ? "*" : ""}</span>
      <div class="cell-sub">estimate${job.uncertain_requests ? html` · <span class="text-warning">${fmtInt(job.uncertain_requests)} uncertain</span>` : ""}</div>`;
  }
  if (job.category === "provider_quota") return html`<span class="small">Download allowance</span><div class="cell-sub">no OpenAI cost</div>`;
  if (job.category === "local_processing") return html`<span class="small">No API cost</span><div class="cell-sub">local CPU</div>`;
  return html`<span class="muted small">No cost</span>`;
}

function progressCell(job) {
  const { done, total } = jobProgress(job);
  const running = job.status === "running";
  if (!total && !running) return html`<span class="muted small">—</span>`;
  const tone = job.status === "failed" ? "danger" : job.status === "completed" ? "success" : "";
  return html`<div class="progress-inline">${progressBar(done, total, { label: `Job ${job.id} progress`, indeterminate: running && !total, tone })}
    <span>${total ? `${fmtInt(done)}/${fmtInt(total)}` : "…"}</span></div>`;
}

/** Compact jobs table shared by Jobs and the dashboard's recent activity. */
export function jobsTable(jobs, { compact = false } = {}) {
  return html`<div class="table-wrap"><table class="table table-cards ${compact ? "compact" : ""}">
    <thead><tr><th>Operation</th><th>Status</th><th>Progress</th>${compact ? "" : html`<th>Category</th>`}
      <th>Created</th>${compact ? "" : html`<th class="num">Duration</th>`}<th>Cost / usage</th></tr></thead>
    <tbody>${jobs.map((job) => html`<tr class="job-row" data-job="${job.id}">
      <td><a class="job-title-link cell-title" href="#/jobs/${job.id}"><span class="job-id">#${job.id}</span> ${job.title}</a>
        <div class="cell-sub">${JOB_TYPE[job.type] || job.type}${job.current_item && LIVE.has(job.status) ? html` · <span class="truncate">${job.current_item}</span>` : ""}</div></td>
      <td data-label="Status">${statusBadge(job.status)}${job.control ? html`<div class="cell-sub">${job.control} requested</div>` : ""}</td>
      <td data-label="Progress">${progressCell(job)}</td>
      ${compact ? "" : html`<td data-label="Category">${jobCategoryBadge(job)}</td>`}
      <td data-label="Created" class="nowrap"><time title="${fmtDate(job.created_at)}">${fmtRelative(job.created_at)}</time></td>
      ${compact ? "" : html`<td data-label="Duration" class="num">${fmtDuration(job.duration_seconds)}</td>`}
      <td data-label="Cost / usage">${usageCell(job)}</td>
    </tr>`)}</tbody></table></div>`;
}

async function listView(root, params, ctx) {
  const filter = FILTERS[params.get("filter")] ? params.get("filter") : "all";
  const category = JOB_CATEGORY[params.get("category")] ? params.get("category") : "";
  const type = JOB_TYPE[params.get("type")] ? params.get("type") : "";
  let page = Number(params.get("page") || 1);
  const link = (f, c = category, t = type) => `#/jobs?filter=${f}${c ? `&category=${c}` : ""}${t ? `&type=${t}` : ""}`;
  let timer = null;
  let stopped = false;
  ctx.setCrumbs([{ label: "Jobs", href: "#/jobs" }, { label: FILTERS[filter].label }]);
  setHTML(root, html`${pageHeader({
      title: "Jobs",
      description: "Background operations keep running when the browser is closed. Paid jobs never resume automatically.",
    })}
    <nav class="summary-strip" aria-label="Job status">${Object.entries(FILTERS).map(([key, meta]) => html`<a class="summary-tile"
      href="${link(key)}" data-status-filter="${key}" ${key === filter ? html`aria-current="true"` : ""}>
      <span>${icon(meta.icon, { size: 14 })}${meta.label}</span><strong data-count="${key}">—</strong></a>`)}</nav>
    <section class="card">
      <div class="toolbar">
        <label class="field-inline" for="job-category">Category
          <select id="job-category" data-job-category><option value="">All categories</option>${Object.entries(JOB_CATEGORY).map(([key, meta]) => html`<option
            value="${key}" ${key === category ? "selected" : ""}>${meta.label}</option>`)}</select></label>
        <label class="field-inline" for="job-type">Operation
          <select id="job-type" data-job-type><option value="">All operations</option>${Object.entries(JOB_TYPE).map(([key, label]) => html`<option
            value="${key}" ${key === type ? "selected" : ""}>${label}</option>`)}</select></label>
        ${category || type ? html`<a class="btn btn-ghost btn-sm" href="${link(filter, "", "")}">${icon("x", { size: 14 })} Clear filters</a>` : ""}
        <span class="result-count" data-list-count></span>
      </div>
      ${category ? html`<p class="small muted toolbar">${JOB_CATEGORY[category].hint}.</p>` : ""}
      <div data-list aria-live="polite">${skeletonRows(5)}</div>
      <div data-pages></div>
    </section>`);
  const list = $("[data-list]", root);
  const pages = $("[data-pages]", root);
  const query = (statuses, size) => ({ status: statuses, category: category || undefined, type: type || undefined, page_size: size });
  let sequence = 0;
  const load = async () => {
    const mine = ++sequence;
    clearTimeout(timer);
    try {
      const [result, ...counts] = await Promise.all([
        api.get("/api/jobs", { ...query(FILTERS[filter].statuses, PAGE_SIZE), page }),
        ...Object.values(FILTERS).map((meta) => api.get("/api/jobs", query(meta.statuses, 5))),
      ]);
      if (stopped || mine !== sequence) return; // superseded by a newer page or poll
      Object.keys(FILTERS).forEach((key, i) => {
        const cell = $(`[data-count="${key}"]`, root);
        if (cell) cell.textContent = fmtInt(counts[i].total);
      });
      $("[data-list-count]", root).textContent = `${fmtInt(result.total)} ${result.total === 1 ? "job" : "jobs"}`;
      setHTML(list, result.jobs.length ? jobsTable(result.jobs)
        : emptyState(filter === "all" && !category && !type ? "No jobs yet" : "No jobs in this view",
          filter === "all" && !category && !type ? "Scans, extractions, downloads and translations appear here once you confirm a plan."
            : "Change the status, category or operation filter."));
      const total = Math.max(1, Math.ceil(result.total / PAGE_SIZE));
      setHTML(pages, result.total ? pager({ page, pages: total, total: result.total, pageSize: PAGE_SIZE, noun: "jobs" }) : "");
      if (result.jobs.some((j) => LIVE.has(j.status))) timer = setTimeout(load, 3000);
    } catch (error) {
      if (!stopped && mine === sequence) setHTML(list, errorBox(error.message));
    }
  };
  const offs = [
    on(root, "click", "[data-page]", (_ev, el) => {
      page = Number(el.dataset.page);
      clearTimeout(timer);
      history.replaceState(null, "", `${link(filter)}${page > 1 ? `&page=${page}` : ""}`);
      load();
    }),
    on(root, "change", "[data-job-category]", (_ev, el) => navigate(link(filter, el.value, type).slice(1))),
    on(root, "change", "[data-job-type]", (_ev, el) => navigate(link(filter, category, el.value).slice(1))),
  ];
  await load();
  return () => {
    stopped = true;
    clearTimeout(timer);
    offs.forEach((off) => off());
  };
}

const CONTROL = {
  pause: ["pause", "Pause", "btn"],
  cancel: ["stop", "Cancel", "btn btn-danger"],
  resume: ["play", "Resume", "btn btn-primary"],
  retry: ["refresh", "Retry failed items", "btn"],
};

function controls(job) {
  return html`<div class="actions">${job.control ? badge(`${job.control} requested`, "warning") : ""}
    ${job.actions.map((a) => html`<button type="button" class="${CONTROL[a][2]}" data-control="${a}">
      ${icon(CONTROL[a][0], { size: 16 })} ${CONTROL[a][1]}</button>`)}</div>`;
}

// Items skipped by the existing-subtitle policy carry a "COVERAGE:" reason prefix.
function coverageReason(reason) {
  if (!reason || !reason.startsWith("COVERAGE: ")) return reason || "";
  return html`${badge("Existing subtitles", "success", "Skipped by the existing-subtitle check: no OpenAI request, no cost")}
    ${reason.slice("COVERAGE: ".length)}`;
}

export function costKindBadge(job) {
  if (job.paid) return badge("Paid · OpenAI", "warning", "Uses OpenAI API requests (estimated cost)");
  if (job.category === "local_processing") {
    return html`${badge("No API cost", "success", "No OpenAI requests and no OpenSubtitles allowance")} ${jobCategoryBadge(job)}`;
  }
  return html`${badge("No cost", "success", "No OpenAI requests")} ${job.category && job.category !== "openai_paid" ? jobCategoryBadge(job) : ""}`;
}

function providerDetail(provider) {
  if (!provider) return "";
  return html`<div class="muted">OpenSubtitles file ${provider.file_id} · ${provider.tier_label || provider.tier || ""}
    ${provider.release ? ` · ${provider.release}` : ""}</div>
    ${provider.download_status ? html`<div>${badge(humanize(provider.download_status), provider.download_status === "completed" ? "success" : provider.download_status === "uncertain" ? "warning" : "muted")}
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
  if (!job.items.length) return emptyState("No items", "This job has no recorded items yet.");
  return html`<div class="table-wrap"><table class="table compact">
    <thead><tr><th class="num">#</th><th>Item</th><th>Status</th><th>Details</th>
      ${paid ? html`<th class="num">Batches</th><th class="num">Tokens</th><th class="num">Cost</th>` : ""}<th class="col-actions"><span class="visually-hidden">Output</span></th></tr></thead>
    <tbody>${job.items.map((item) => html`<tr>
      <td class="num muted top">${item.seq + 1}</td>
      <td class="wrap top">${item.label}${item.output_name ? html`<div class="cell-sub">→ <code>${item.output_name}</code></div>` : ""}</td>
      <td class="top">${badge(humanize(item.status), ITEM_STATUS[item.status] || "muted", "", "badge-dot")}</td>
      <td class="small wrap top">${coverageReason(item.reason)}${providerDetail(item.provider)}
        ${item.validation && item.validation.analysis_id ? syncItemDetail(item)
          : item.validation ? html`<div class="${item.validation.passed ? "text-success" : "text-danger"}">Validation ${item.validation.passed ? "passed" : "failed"}: ${item.validation.message}</div>` : ""}
        ${item.sync && !item.validation ? html`<div class="muted">${item.sync.reference ? `Reference: ${item.sync.reference}` : ""}</div>` : ""}
        ${item.uncertain_requests ? html`<div class="text-warning">${item.uncertain_requests} uncertain request(s)</div>` : ""}</td>
      ${paid ? html`<td class="num top">${fmtInt(item.batches_done)}/${fmtInt(item.batches_total)}</td>
        <td class="num top">${fmtInt(item.input_tokens + item.output_tokens)}</td>
        <td class="num top">${item.requests ? fmtUSD(item.cost_usd) : "—"}${item.cost_unknown ? "*" : ""}</td>` : ""}
      <td class="col-actions top">${item.downloadable ? html`<a class="btn btn-xs" href="/api/jobs/${job.id}/items/${item.id}/download"
        aria-label="Download ${item.output_name}" title="Download ${item.output_name}">${icon("download", { size: 14 })} Output</a>` : ""}</td>
    </tr>`)}</tbody></table></div>`;
}

function syncItemDetail(item) {
  const [label, tone] = OUTCOME[item.validation.outcome] || [item.validation.label || item.validation.outcome, "muted"];
  return html`<div>${badge(label, tone, "", "badge-dot")}</div>`;
}

function usagePanel(job) {
  if (job.category === "provider_quota") {
    return html`<div class="detail-panel"><h3>${icon("globe", { size: 16 })} OpenSubtitles allowance</h3>
      <p class="small muted">Each completed or uncertain item may have used one OpenSubtitles download. No OpenAI requests.</p>
      ${job.quota ? html`<dl class="kv"><dt>Downloads authorized</dt><dd class="nums">${fmtInt(job.quota.authorized)}</dd>
        <dt>Uncertain</dt><dd class="nums">${fmtInt(job.quota.uncertain)}</dd>
        <dt>Remaining (last reported)</dt><dd class="nums">${job.quota.remaining ?? "unknown"}</dd></dl>` : ""}</div>`;
  }
  if (job.paid) {
    return html`<div class="detail-panel"><h3>${icon("coin", { size: 16 })} Cost (estimates)</h3><dl class="kv">
        <dt>Input tokens</dt><dd class="nums">${fmtInt(job.input_tokens)}</dd>
        <dt>Output tokens</dt><dd class="nums">${fmtInt(job.output_tokens)}</dd>
        <dt>Requests</dt><dd class="nums">${fmtInt(job.requests)}</dd>
        <dt>Estimated cost</dt><dd><strong class="nums">${fmtUSD(job.cost_usd)}</strong>${job.cost_unknown ? " (some usage unpriced)" : ""}</dd>
        <dt>Uncertain</dt><dd>${job.uncertain_requests ? html`${fmtInt(job.uncertain_requests)} request(s), up to ~${fmtUSD(job.uncertain_cost_estimate_usd)}` : "none"}</dd>
        <dt>Spending ceiling</dt><dd>${job.budget_usd ? fmtUSD(job.budget_usd) : "none"}</dd>
      </dl><p class="muted xsmall">Derived from usage reported by OpenAI; not billing data.</p></div>`;
  }
  return html`<div class="detail-panel"><h3>${icon("coin", { size: 16 })} Cost</h3>
    <p class="small">No paid API calls and no provider allowance used.</p>${jobCategoryBadge(job)}</div>`;
}

function overview(job) {
  const counts = job.item_counts;
  const progressDone = job.batches_total && job.type !== "batch_translate" ? job.batches_done : job.processed_items;
  const progressTotal = job.batches_total && job.type !== "batch_translate" ? job.batches_total : job.total_items;
  const outputs = job.items.filter((item) => item.downloadable);
  return html`<div class="detail-grid">
      <div class="detail-panel"><h3>${icon("jobs", { size: 16 })} Progress</h3>
        <div class="progress-inline">${progressBar(progressDone, progressTotal, { label: "Job progress", indeterminate: job.status === "running" && !progressTotal })}
          <span>${fmtInt(percent(progressDone, progressTotal))}%</span></div>
        <dl class="kv">
          <dt>Items</dt><dd class="nums">${fmtInt(job.processed_items)} / ${fmtInt(job.total_items)} processed</dd>
          ${job.batches_total && (job.type !== "batch_translate" || job.current_item) ? html`<dt>${job.type.includes("scan") ? "Videos"
            : job.type === "batch_translate" ? "Current file" : "Batches"}</dt><dd class="nums">${fmtInt(job.batches_done)} / ${fmtInt(job.batches_total)}${job.type === "batch_translate" ? " batches" : ""}</dd>` : ""}
          <dt>Current</dt><dd class="wrap">${job.current_item || "—"}</dd>
          <dt>Outcome</dt><dd>${Object.keys(counts).length ? Object.entries(counts).map(([k, v]) => badge(`${v} ${humanize(k).toLowerCase()}`, ITEM_STATUS[k] || "muted")) : "—"}</dd>
        </dl></div>
      <div class="detail-panel"><h3>${icon("clock", { size: 16 })} Timing</h3><dl class="kv">
          <dt>Created</dt><dd class="nums">${fmtDate(job.created_at)}</dd>
          <dt>Started</dt><dd class="nums">${fmtDate(job.started_at)}</dd>
          <dt>Finished</dt><dd class="nums">${fmtDate(job.finished_at)}</dd>
          <dt>Execution time</dt><dd class="nums">${fmtDuration(job.duration_seconds)}</dd>
          <dt>Attempt</dt><dd class="nums">${fmtInt(job.attempt)}</dd>
        </dl></div>
      ${usagePanel(job)}
    </div>
    ${outputs.length ? html`<h3 class="subhead">Outputs</h3><ul class="plain-list">${outputs.slice(0, 10).map((item) => html`<li class="row">
        ${icon("file", { size: 16 })}<code>${item.output_name}</code><span class="spacer"></span>
        <a class="btn btn-xs" href="/api/jobs/${job.id}/items/${item.id}/download">${icon("download", { size: 14 })} Download</a></li>`)}</ul>
      ${outputs.length > 10 ? html`<p class="muted small">${fmtInt(outputs.length - 10)} more in Items.</p>` : ""}` : ""}`;
}

function logList(job) {
  if (!job.events.length) return emptyState("No log entries", "Events appear here while the job runs.", "", "jobs");
  return html`<ol class="log">${job.events.map((e) => html`<li class="log-${e.level}"><time>${fmtDate(e.ts)}</time>
    <span class="lvl">${e.level}</span><span>${e.message}</span></li>`)}</ol>`;
}

function detail(job, tab) {
  const errors = job.events.filter((e) => e.level === "error").length;
  return html`${pageHeader({
      title: html`<span class="job-id">#${job.id}</span> ${job.title}`,
      back: { href: "#/jobs", label: "All jobs" },
      meta: html`${JOB_TYPE[job.type] || job.type} · attempt ${job.attempt} · ${costKindBadge(job)}`,
      actions: html`<div class="header-side">${statusBadge(job.status)}${controls(job)}</div>`,
    })}
    ${job.needs_uncertain_ack ? callout("warning", html`<strong>${uncertainText(job).banner}</strong> ${uncertainText(job).body(job)}
      Resuming will ask you to acknowledge this.`) : ""}
    ${job.params?.scope ? html`<p class="small" data-job-scope><strong>Scope:</strong> ${scopeText(job.params.scope)}</p>` : ""}
    ${job.error ? callout(job.status === "interrupted" ? "warning" : "danger", job.error) : ""}
    ${job.coverage_skips ? callout("info", html`<strong>${fmtInt(job.coverage_skips)} item(s) not translated</strong>
      because Portuguese subtitles already exist (external or embedded), need review, or could not be ruled out.
      They made no OpenAI requests and add nothing to the cost.`) : ""}
    <section class="card">
      <div class="card-header">${tabList({
        id: "job", label: "Job sections", active: tab, attr: "data-job-tab",
        tabs: [
          { key: "overview", label: "Overview", icon: "dashboard" },
          ...(job.type === "sync_analyze" ? [{ key: "results", label: "Review results", icon: "sparkles" }] : []),
          { key: "items", label: "Items", icon: "layers", count: job.items.length },
          { key: "log", label: errors ? `Log · ${errors} error${errors === 1 ? "" : "s"}` : "Log", icon: "jobs", count: job.events.length },
        ],
      })}</div>
      <div class="card-body">
        ${tabPanel("job", "overview", tab, overview(job))}
        ${job.type === "sync_analyze" ? tabPanel("job", "results", tab, LIVE.has(job.status)
          ? html`<p class="muted small">Results can be reviewed when the analysis job has finished.</p>`
          : html`<div data-sync-review-mount></div>`) : ""}
        ${tabPanel("job", "items", tab, itemsTable(job))}
        ${tabPanel("job", "log", tab, logList(job))}
      </div>
    </section>`;
}

async function detailView(root, jobId, ctx) {
  let timer = null;
  let stopped = false;
  let job = null;
  let tab = "overview";
  let firstLoad = true;
  let wasLive = false;
  let reviewOff = null;
  ctx.setCrumbs([{ label: "Jobs", href: "#/jobs" }, { label: `#${jobId}` }]);
  const mountReview = () => {
    const mount = root.querySelector("[data-sync-review-mount]");
    if (!mount) return;
    if (reviewOff) reviewOff();
    mountSyncReview(mount, job, { onStarted: (started) => navigate(`/jobs/${started.id}`) }).then((off) => {
      reviewOff = off;
    });
  };
  const load = async () => {
    try {
      job = await api.get(`/api/jobs/${jobId}`);
      if (stopped) return;
      // A finished analysis opens on its results (also when it finishes while the overview is shown).
      const live = LIVE.has(job.status);
      if (job.type === "sync_analyze" && !live && (firstLoad || (wasLive && tab === "overview"))) tab = "results";
      firstLoad = false;
      wasLive = live;
      rerender(root, detail(job, tab));
      mountReview();
      document.title = `Job #${job.id} · Subtitle Translator`;
      if (LIVE.has(job.status) || job.control) timer = setTimeout(load, 2000);
    } catch (error) {
      if (stopped) return;
      setHTML(root, error.status === 404 ? emptyState("Job not found", "It may have been removed, or the link is wrong.",
        html`<a class="btn" href="#/jobs">All jobs</a>`) : errorBox(error.message));
      if (error.status !== 404) timer = setTimeout(load, 5000);
    }
  };
  const act = async (action, body = {}) => {
    try {
      await api.post(`/api/jobs/${jobId}/${action}`, body);
      toast(`${action[0].toUpperCase() + action.slice(1)} requested`, "success");
    } catch (error) {
      // After leaving the job page the acknowledgement dialog is not opened; the error shows as a toast.
      if (error.status === 409 && /acknowledg/i.test(error.message) && !stopped) {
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
          <button class="btn btn-primary" type="submit">${icon("play", { size: 16 })} ${action === "retry" ? "Retry" : "Resume"}</button></div></form>`,
    });
    modal.content.querySelector("[data-ack]").addEventListener("submit", (ev) => {
      ev.preventDefault();
      modal.close();
      act(action, { acknowledge_uncertain: true });
    });
  };
  const offs = [
    on(root, "click", "[data-control]", async (_ev, el) => {
      const action = el.dataset.control;
      if (action === "cancel") {
        const ok = await confirmDialog({
          title: `Cancel job #${jobId}?`,
          body: html`<p>The job stops after the current step. Completed files and checkpoints are kept; nothing is deleted.</p>`,
          confirmLabel: "Cancel job", tone: "danger", iconName: "stop",
        });
        if (!ok) return;
      }
      if ((action === "resume" || action === "retry") && job?.needs_uncertain_ack) {
        ackDialog(action);
        return;
      }
      act(action);
    }),
    bindTabs(root, (key) => {
      tab = key;
    }),
  ];
  await load();
  return () => {
    stopped = true;
    clearTimeout(timer);
    if (reviewOff) reviewOff();
    offs.forEach((off) => off());
  };
}

export async function jobsView(root, params, ctx, parts) {
  if (parts[1]) {
    const id = Number(parts[1]);
    if (!Number.isInteger(id)) {
      navigate("/jobs");
      return () => {};
    }
    return detailView(root, id, ctx);
  }
  return listView(root, params, ctx);
}
