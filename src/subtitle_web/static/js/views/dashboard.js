import { api } from "../api.js";
import {
  COVERAGE, JOB_TYPE, badge, callout, coverageBar, coverageLegend, emptyState, errorBox, fmtOffset, freshnessBadge,
  jobCategoryBadge, progressBar, statusBadge, toast,
} from "../components.js";
import { fmtDate, fmtInt, fmtRelative, fmtUSD, html, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";

export function jobRow(job) {
  const active = job.status === "running";
  const total = job.batches_total || job.total_items;
  const done = job.batches_total ? job.batches_done : job.processed_items;
  return html`<a class="job-row" href="#/jobs/${job.id}">
    <div class="job-row-main">
      <div class="job-row-title"><span class="muted">#${job.id}</span> ${job.title}</div>
      <div class="muted small">${JOB_TYPE[job.type] || job.type} · ${fmtRelative(job.created_at)}
        ${job.current_item ? html` · <span class="truncate">${job.current_item}</span>` : ""}</div>
      ${active || job.status === "paused" ? progressBar(done, total, { label: `Job ${job.id} progress`, indeterminate: active && !total }) : ""}
    </div>
    <div class="job-row-side">${statusBadge(job.status)}
      ${job.paid ? html`<span class="small muted" title="Paid OpenAI work (estimate)">${fmtUSD(job.cost_usd)}</span>`
        : jobCategoryBadge(job)}</div>
  </a>`;
}

function spendingBars(days) {
  const max = Math.max(...days.map((d) => d.cost_usd + d.uncertain_estimate_usd), 0.0001);
  return html`<div class="bars" role="img" aria-label="Estimated spending, last ${days.length} days">
    ${days.map((d) => html`<span class="bar" data-pct="${((d.cost_usd / max) * 100).toFixed(1)}"
      title="${d.day}: ${fmtUSD(d.cost_usd)}${d.uncertain_requests ? ` (+${d.uncertain_requests} uncertain)` : ""}"></span>`)}
  </div>`;
}

function libraryCard(lib) {
  const s = lib.summary;
  const unit = lib.kind === "tv" ? "episodes" : "movies";
  return html`<section class="card library-card">
    <header class="card-header">
      <h2>${icon(lib.kind === "tv" ? "tv" : "film")} ${lib.label}</h2>
      <div>${freshnessBadge(lib)}</div>
    </header>
    <div class="big-number">${fmtInt(s.total)} <span>${unit}</span></div>
    <h3 class="subhead">Effective PT-BR coverage <span class="muted small">external files + embedded tracks</span></h3>
    ${coverageBar(s.effective || {}, s.total, COVERAGE, "Effective PT-BR coverage")}
    ${coverageLegend(s.effective || {}, COVERAGE, { hideEmpty: true })}
    <div class="stat-row tight" data-coverage-stats>
      <a class="stat link" href="#/library?lib=${lib.key}&ptbr_available=1" title="Each item counted once, external and/or embedded">
        <span>PT-BR available</span><strong data-stat="ptbr_effective">${fmtInt(s.ptbr_effective)}</strong>
        <small class="muted">${fmtInt(s.ptbr_external)} external · ${fmtInt(s.ptbr_embedded)} embedded${s.ptbr_both ? ` · ${fmtInt(s.ptbr_both)} both` : ""}</small></a>
      <a class="stat link" href="#/library?lib=${lib.key}&extract_ptbr=1" title="Embedded PT-BR text tracks without an external .pt-BR.srt">
        <span>PT-BR extractable</span><strong data-stat="extract_ptbr">${fmtInt(s.extract_ptbr)}</strong></a>
      <a class="stat link" href="#/library?lib=${lib.key}&generic_pt=1"><span>Generic PT</span><strong data-stat="generic_pt">${fmtInt(s.generic_pt)}</strong></a>
      <a class="stat link" href="#/library?lib=${lib.key}&translatable=1"><span>Needs translation</span><strong data-stat="translatable">${fmtInt(s.translatable)}</strong></a>
      <a class="stat link" href="#/library?lib=${lib.key}&needs_review=1"><span>Needs review</span><strong data-stat="needs_review">${fmtInt(s.needs_review)}</strong></a>
      <a class="stat link" href="#/library?lib=${lib.key}&missing=1" title="No PT-BR anywhere (inspected items only)"><span>Missing PT-BR</span><strong>${fmtInt(s.missing_pt_br)}</strong></a>
      <a class="stat link" href="#/library?lib=${lib.key}&extractable=1"><span>English extractable</span><strong>${fmtInt(s.extractable)}</strong></a>
      <a class="stat link" href="#/library?lib=${lib.key}&discovery_incomplete=1" title="Embedded subtitles not inspected or inspection failed">
        <span>Discovery incomplete</span><strong data-stat="discovery_incomplete">${fmtInt(s.discovery_incomplete)}</strong></a>
    </div>
    <details class="external-categories"><summary class="small">External subtitle files (CLI categories)</summary>
      ${coverageBar(s.categories, s.total)}
      ${coverageLegend(s.categories)}
    </details>
    ${lib.last_scan && lib.last_scan.status === "failed" ? callout("warning",
      html`Last scan failed ${fmtRelative(lib.last_scan.finished_at)}: ${lib.last_scan.message}. Showing the previous inventory.`) : ""}
    <footer class="card-actions">
      <button class="btn btn-sm" data-action="scan" data-lib="${lib.key}" data-kind="library">${icon("refresh")} Scan</button>
      <button class="btn btn-sm" data-action="scan" data-lib="${lib.key}" data-kind="coverage">${icon("search")} Discover embedded</button>
      <a class="btn btn-sm btn-ghost" href="#/library?lib=${lib.key}">Open library</a>
    </footer>
  </section>`;
}

const DOWNLOAD_TONE = { completed: "success", failed: "danger", skipped: "muted", uncertain: "warning", expired: "warning" };
const OP_TONE = { completed: "success", failed: "danger", cancelled: "muted", recovery_needed: "warning" };

function providerCard(p) {
  const counts = p.searches || {};
  const allowance = p.allowance || {};
  return html`<section class="card" data-provider-card><header class="card-header"><h2>OpenSubtitles</h2>
      ${badge(p.configured ? "Configured" : p.enabled ? "Not configured" : "Disabled", p.configured ? "success" : "muted")}</header>
    ${p.configured ? html`<div class="stat-row tight">
        <a class="stat link" href="#/library?provider_match=1" title="Items with a recommended PT-BR result (search not expired)"><span>PT-BR matches</span><strong data-stat="provider_match">${fmtInt(counts.match)}</strong></a>
        <div class="stat"><span>Need a choice</span><strong>${fmtInt(counts.ambiguous)}</strong></div>
        <div class="stat"><span>No result</span><strong>${fmtInt(counts.none)}</strong></div>
        <div class="stat"><span>Search failed</span><strong>${fmtInt(counts.error)}</strong></div>
        <div class="stat"><span>Expired</span><strong>${fmtInt(counts.expired)}</strong></div>
        <div class="stat"><span>Downloads left</span><strong data-stat="allowance">${allowance.known ? fmtInt(allowance.remaining) : "unknown"}</strong></div>
      </div>
      ${p.last_error ? callout("warning", html`Last provider error: ${p.last_error}`) : ""}
      <h3 class="subhead">Recent downloads</h3>
      ${p.recent_downloads?.length ? html`<ul class="plain-list small">${p.recent_downloads.map((d) => html`<li>
          ${badge(d.status, DOWNLOAD_TONE[d.status] || "muted")} <span class="wrap">${d.label}</span>
          <span class="muted">${d.language}${d.variant ? ` · ${d.variant}` : ""} · ${fmtRelative(d.updated_at)}</span>
          ${d.job_id ? html` <a href="#/jobs/${d.job_id}">#${d.job_id}</a>` : ""}</li>`)}</ul>`
        : html`<p class="muted small">No downloads yet.</p>`}`
      : html`<p class="muted small">Set <code>ST_OPENSUBTITLES_API_KEY</code> (and optionally an account) on the server
        to search and download subtitles. Coverage and translation work without it.</p>`}
  </section>`;
}

function operationsCard(ops) {
  return html`<section class="card"><header class="card-header"><h2>Subtitle changes</h2>
      <span class="muted small">timing adjustments and restorations</span></header>
    ${ops?.length ? html`<ul class="plain-list small">${ops.map((op) => html`<li>
        ${badge(op.status.replace("_", " "), OP_TONE[op.status] || "info")}
        ${op.kind === "timing_adjust" ? `Timing ${fmtOffset(op.offset_ms)}` : "Restore"} · <code>${op.filename}</code>
        <span class="muted">${fmtRelative(op.created_at)}</span>${op.job_id ? html` <a href="#/jobs/${op.job_id}">#${op.job_id}</a>` : ""}</li>`)}</ul>`
      : html`<p class="muted small">No subtitle files changed yet. Every change keeps a verified backup.</p>`}
  </section>`;
}

function render(data) {
  const storage = data.storage;
  const health = data.health;
  const spend = data.spending;
  const lastScan = data.libraries
    .map((l) => l.last_successful_scan?.finished_at || 0)
    .reduce((a, b) => Math.max(a, b), 0);
  return html`
    <div class="page-header"><div><h1>Dashboard</h1>
      <p class="muted">Subtitle coverage and processing across the homelab libraries.</p></div></div>

    ${!storage.ok ? callout("danger", html`<strong>Media storage unavailable.</strong> ${storage.message}
      NAS-dependent actions are disabled; inventories below are shown as stale.`) : ""}

    <div class="grid grid-4">
      <section class="card kpi"><div class="kpi-icon tone-${storage.ok ? "success" : "danger"}">${icon("disk")}</div>
        <div><h3>NAS</h3><strong>${storage.ok ? "Mounted" : "Unavailable"}</strong>
          <p class="muted small truncate" title="${storage.message}">${storage.actual_source || storage.mount_point || storage.state}</p></div></section>
      <section class="card kpi"><div class="kpi-icon tone-${health.status === "ok" ? "success" : "warning"}">${icon("heart")}</div>
        <div><h3>Application</h3><strong>${health.status === "ok" ? "Healthy" : "Degraded"}</strong>
          <p class="muted small">Worker ${health.worker_alive ? "running" : "stopped"} ·
            ffmpeg ${health.ffmpeg ? "found" : "missing"} · OpenAI ${health.openai_configured ? "configured" : "not configured"}</p></div></section>
      <section class="card kpi"><div class="kpi-icon tone-info">${icon("coin")}</div>
        <div><h3>Estimated spend</h3><strong>${fmtUSD(spend.today.cost_usd)} today</strong>
          <p class="muted small">${fmtUSD(spend.this_month.cost_usd)} this month
            ${spend.this_month.uncertain_requests ? html` · ${badge(`${spend.this_month.uncertain_requests} uncertain`, "warning", "Requests with unknown outcome")}` : ""}</p></div></section>
      <section class="card kpi"><div class="kpi-icon tone-violet">${icon("refresh")}</div>
        <div><h3>Last successful scan</h3><strong>${lastScan ? fmtRelative(lastScan) : "Never"}</strong>
          <p class="muted small">${lastScan ? fmtDate(lastScan) : "Run a scan to build the inventory"}</p></div></section>
    </div>

    <div class="grid grid-2">${data.libraries.length ? data.libraries.map(libraryCard)
      : emptyState("No libraries configured", "Configure ST_MOVIES_ROOT and ST_TV_ROOT on the server.")}</div>

    <div class="grid grid-2">
      <section class="card"><header class="card-header"><h2>Active jobs</h2><a href="#/jobs" class="small">All jobs</a></header>
        ${data.jobs.active.length ? html`<div class="job-list">${data.jobs.active.map(jobRow)}</div>`
          : html`<p class="muted">No active jobs.</p>`}
        <h3 class="subhead">Recent</h3>
        ${data.jobs.recent.length ? html`<div class="job-list">${data.jobs.recent.slice(0, 5).map(jobRow)}</div>`
          : html`<p class="muted">No jobs yet.</p>`}
      </section>
      <section class="card"><header class="card-header"><h2>Spending (estimates)</h2>
          <span class="muted small" title="${spend.disclaimer}">${icon("info", { size: 14 })} not billing data</span></header>
        ${spendingBars(spend.daily)}
        <div class="stat-row tight">
          <div class="stat"><span>Today</span><strong>${fmtUSD(spend.today.cost_usd)}</strong></div>
          <div class="stat"><span>This month</span><strong>${fmtUSD(spend.this_month.cost_usd)}</strong></div>
          <div class="stat"><span>Tokens this month</span><strong>${fmtInt(spend.this_month.input_tokens + spend.this_month.output_tokens)}</strong></div>
        </div>
        <h3 class="subhead">Recent errors</h3>
        ${data.recent_errors.length ? html`<ul class="error-list">${data.recent_errors.map((e) => html`<li>
            <a href="#/jobs/${e.job_id}">#${e.job_id}</a> <span class="muted small">${fmtRelative(e.ts)}</span>
            <div class="small wrap">${e.message}</div></li>`)}</ul>` : html`<p class="muted">No recent errors.</p>`}
      </section>
    </div>
    <div class="grid grid-2">
      ${data.provider ? providerCard(data.provider) : ""}
      ${operationsCard(data.subtitle_operations)}
    </div>
    <p class="muted small">Version ${data.version} · updated ${fmtDate(Date.now() / 1000)}</p>`;
}

export async function dashboardView(root, _params, ctx) {
  let timer = null;
  let stopped = false;
  const load = async () => {
    try {
      const data = await api.get("/api/status");
      if (stopped) return;
      setHTML(root, render(data));
      ctx.updateShell(data);
      const busy = data.jobs.active.some((j) => j.status === "running" || j.status === "pending");
      timer = setTimeout(load, busy ? 3000 : 15000);
    } catch (error) {
      if (stopped) return;
      setHTML(root, errorBox(error.message));
      timer = setTimeout(load, 10000);
    }
  };
  const off = on(root, "click", "[data-action=scan]", async (_ev, el) => {
    el.disabled = true;
    try {
      const result = await api.post("/api/scans", { libraries: [el.dataset.lib], kind: el.dataset.kind });
      toast(result.created ? `Scan job #${result.job_id} queued` : `Scan already in progress (job #${result.job_id})`, "success");
      clearTimeout(timer);
      load();
    } catch (error) {
      toast(error.message, "danger");
      el.disabled = false;
    }
  });
  await load();
  return () => {
    stopped = true;
    clearTimeout(timer);
    off();
  };
}
