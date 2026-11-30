import { api } from "../api.js";
import {
  COVERAGE, allowanceText, badge, callout, coverageBar, coverageLegend, emptyState, errorBox, fmtOffset, freshnessBadge,
  humanize, pageHeader, progressBar, toast,
} from "../components.js";
import { fmtDate, fmtInt, fmtRelative, fmtUSD, html, on, percent, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { jobsTable } from "./jobs.js";

function sum(libraries, key) {
  return libraries.reduce((total, lib) => total + (lib.summary?.[key] || 0), 0);
}

function kpis(data) {
  const libs = data.libraries;
  const total = sum(libs, "total");
  const covered = sum(libs, "ptbr_effective");
  const review = sum(libs, "needs_review");
  const discovery = sum(libs, "discovery_incomplete");
  const byKind = (kind) => libs.filter((l) => l.kind === kind).reduce((n, l) => n + (l.summary?.total || 0), 0);
  return html`<div class="kpis" data-kpis>
    <section class="card kpi"><div class="kpi-label">${icon("library", { size: 16 })} Media items</div>
      <div class="kpi-value" data-kpi="total">${fmtInt(total)}</div>
      <div class="kpi-sub">${fmtInt(byKind("movie"))} movies · ${fmtInt(byKind("tv"))} episodes</div></section>
    <section class="card kpi"><div class="kpi-label">${icon("checkCircle", { size: 16 })} Effective PT-BR coverage</div>
      <div class="kpi-value" data-kpi="coverage">${total ? `${percent(covered, total)}%` : "—"}</div>
      ${progressBar(covered, total, { label: "Effective PT-BR coverage", tone: "success" })}
      <div class="kpi-sub">${fmtInt(covered)} of ${fmtInt(total)} items · external file or embedded track, each counted once</div></section>
    <section class="card kpi"><div class="kpi-label">${icon("captions", { size: 16 })} Missing PT-BR</div>
      <div class="kpi-value" data-kpi="missing">${fmtInt(sum(libs, "missing_pt_br"))}</div>
      <div class="kpi-sub">Inspected items without standard Brazilian Portuguese</div></section>
    <section class="card kpi"><div class="kpi-label">${icon("alert", { size: 16 })} Needs attention</div>
      <div class="kpi-value" data-kpi="attention">${fmtInt(review + discovery)}</div>
      <div class="kpi-sub">${fmtInt(review)} to review · ${fmtInt(discovery)} discovery incomplete</div></section>
  </div>`;
}

/** Linked, counted recommended actions; counts are the server's summary fields. */
function actionRows(lib) {
  const s = lib.summary;
  const base = `#/library?lib=${lib.key}`;
  const rows = [
    ["discovery_incomplete", "Discover embedded subtitles", "Not inspected yet, or inspection failed", "search", "discovery_incomplete"],
    ["needs_review", "Review existing Portuguese", "Generic, partial or SDH-only PT, or conflicting metadata", "alert", "needs_review"],
    ["missing_pt_br", "Missing PT-BR", "Search OpenSubtitles or translate from English", "globe", "missing"],
    ["translatable", "Ready to translate", "English source, nothing Portuguese (paid, needs a plan)", "translate", "translatable"],
    ["extract_ptbr", "Extract embedded PT-BR", "Optional: write a .pt-BR.srt file, no cost", "extract", "extract_ptbr"],
    ["extractable", "English extractable", "Embedded English text track eligible for extraction", "extract", "extractable"],
    ["generic_pt", "Generic Portuguese", "Portuguese not confirmed as Brazilian", "captions", "generic_pt"],
  ];
  return html`<div class="action-list">${rows.map(([key, label, hint, ic, param]) => html`<a class="action-row" href="${base}&${param}=1"
      title="Open the ${lib.label} library filtered to: ${label}">
    ${icon(ic, { size: 16 })}<span class="action-label">${label}<small>${hint}</small></span>
    <strong data-stat="${key === "missing_pt_br" ? "missing" : key}" class="${s[key] ? "" : "muted"}">${fmtInt(s[key])}</strong>
    ${icon("chevronRight", { size: 16, className: "chev" })}</a>`)}</div>`;
}

function libraryCard(lib) {
  const s = lib.summary;
  const unit = lib.kind === "tv" ? "episodes" : "movies";
  // ptbr_external / ptbr_embedded overlap by ptbr_both: split them without double counting.
  const both = s.ptbr_both || 0;
  const externalOnly = Math.max(0, (s.ptbr_external || 0) - both);
  const embeddedOnly = Math.max(0, (s.ptbr_embedded || 0) - both);
  return html`<section class="card library-card" data-library="${lib.key}">
    <header class="card-header">
      <h2>${icon(lib.kind === "tv" ? "tv" : "film")} ${lib.label}</h2>
      ${freshnessBadge(lib)}
    </header>
    <div class="card-body">
      <div class="lib-summary"><span class="big" data-stat="ptbr_effective">${fmtInt(s.ptbr_effective)}</span>
        <span class="of">of ${fmtInt(s.total)} ${unit} have PT-BR</span>
        <span class="pct">${s.total ? `${percent(s.ptbr_effective, s.total)}%` : "—"}</span></div>
      ${coverageBar(s.effective || {}, s.total, COVERAGE, `${lib.label} effective PT-BR coverage`)}
      ${coverageLegend(s.effective || {}, COVERAGE, { hideEmpty: true })}
      <div class="source-split" title="Where the PT-BR of covered items comes from (each item counted once)">
        <a class="stat" href="#/library?lib=${lib.key}&ptbr_external=1"><span>External file only</span><strong>${fmtInt(externalOnly)}</strong></a>
        <a class="stat" href="#/library?lib=${lib.key}&ptbr_embedded=1"><span>Embedded track only</span><strong>${fmtInt(embeddedOnly)}</strong></a>
        <div class="stat"><span>Both</span><strong>${fmtInt(both)}</strong></div>
      </div>
      <h3 class="subhead">Recommended actions</h3>
      ${actionRows(lib)}
      <details class="refine"><summary>External subtitle files (CLI categories)</summary>
        ${coverageBar(s.categories, s.total, undefined, `${lib.label} external subtitle categories`)}
        ${coverageLegend(s.categories)}
      </details>
      ${lib.last_scan && lib.last_scan.status === "failed" ? callout("warning",
        html`Last scan failed ${fmtRelative(lib.last_scan.finished_at)}: ${lib.last_scan.message}. Showing the previous inventory.`) : ""}
    </div>
    <footer class="card-footer">
      <button class="btn btn-sm" data-action="scan" data-lib="${lib.key}" data-kind="library">${icon("refresh", { size: 16 })} Scan</button>
      <button class="btn btn-sm" data-action="scan" data-lib="${lib.key}" data-kind="coverage">${icon("search", { size: 16 })} Discover embedded</button>
      <span class="spacer"></span>
      <a class="btn btn-sm btn-ghost" href="#/library?lib=${lib.key}">Open library ${icon("chevronRight", { size: 16 })}</a>
    </footer>
  </section>`;
}

function serviceRow(ok, label, value, title = "") {
  const state = ok === null ? "warn" : ok ? "ok" : "bad";
  return html`<li title="${title}"><span class="row"><span class="status-dot ${state}" aria-hidden="true"></span>${label}</span>
    <span class="${ok === false ? "text-danger" : "muted"}">${value}</span></li>`;
}

function servicesCard(data) {
  const { storage, health, provider } = data;
  const lastScan = data.libraries.map((l) => l.last_successful_scan?.finished_at || 0).reduce((a, b) => Math.max(a, b), 0);
  const allowance = provider?.allowance || {};
  return html`<section class="card" data-services><header class="card-header"><h2>${icon("server", { size: 18 })} Services</h2>
      ${badge(health.status === "ok" ? "Healthy" : "Degraded", health.status === "ok" ? "success" : "warning", "", "badge-dot")}</header>
    <div class="card-body tight"><ul class="source-list">
      ${serviceRow(storage.ok, "NAS storage", storage.ok ? "Mounted" : "Unavailable", storage.message)}
      ${serviceRow(health.worker_alive, "Background worker", health.worker_alive ? "Running" : "Stopped")}
      ${serviceRow(health.ffmpeg && health.ffprobe, "ffmpeg / ffprobe", `${health.ffmpeg ? "found" : "missing"} / ${health.ffprobe ? "found" : "missing"}`)}
      ${serviceRow(health.openai_configured ? true : null, "OpenAI", health.openai_configured ? "Configured" : "Not configured")}
      ${provider ? serviceRow(provider.configured ? true : null, "OpenSubtitles",
        provider.configured ? (allowance.known ? `${allowanceText(allowance)} downloads left` : "Configured · allowance unknown")
          : provider.enabled ? "Not configured" : "Disabled",
        allowance.updated_at ? `Allowance last reported ${fmtDate(allowance.updated_at)}` : "") : ""}
      ${serviceRow(lastScan ? true : null, "Last successful scan", lastScan ? fmtRelative(lastScan) : "Never", lastScan ? fmtDate(lastScan) : "")}
    </ul></div>
    <footer class="card-footer"><span class="muted xsmall">Version ${data.version}</span><span class="spacer"></span>
      <a class="btn btn-sm btn-ghost" href="#/settings?tab=system">System status ${icon("chevronRight", { size: 16 })}</a></footer>
  </section>`;
}

function activityCard(data) {
  const seen = new Set();
  const jobs = [...data.jobs.active, ...data.jobs.recent].filter((j) => !seen.has(j.id) && seen.add(j.id)).slice(0, 8);
  return html`<section class="card card-flush" data-activity><header class="card-header"><h2>${icon("jobs", { size: 18 })} Recent activity</h2>
      <a href="#/jobs" class="btn btn-sm btn-ghost">All jobs ${icon("chevronRight", { size: 16 })}</a></header>
    ${jobs.length ? jobsTable(jobs, { compact: true })
      : emptyState("No jobs yet", "Scans, extractions, downloads and translations appear here.", "", "jobs")}
  </section>`;
}

function spendingBars(days) {
  const max = Math.max(...days.map((d) => d.cost_usd + d.uncertain_estimate_usd), 0.0001);
  const total = days.reduce((n, d) => n + d.cost_usd, 0);
  return html`<div class="bars" role="img" aria-label="Estimated OpenAI spending per day, last ${days.length} days: ${fmtUSD(total)} in total">
    ${days.map((d) => html`<span class="bar ${d.cost_usd ? "" : "zero"}" data-pct="${((d.cost_usd / max) * 100).toFixed(1)}"
      title="${d.day}: ${fmtUSD(d.cost_usd)}${d.uncertain_requests ? ` (+${d.uncertain_requests} uncertain)` : ""}"></span>`)}
  </div>${days.length ? html`<div class="bars-axis"><span>${days[0].day}</span><span>${days[days.length - 1].day}</span></div>` : ""}`;
}

function spendingCard(spend) {
  return html`<section class="card"><header class="card-header"><h2>${icon("coin", { size: 18 })} OpenAI spending</h2>
      ${badge("Estimates", "outline", spend.disclaimer)}</header>
    <div class="card-body">
      ${spendingBars(spend.daily)}
      <div class="stat-row">
        <div class="stat"><span>Today</span><strong>${fmtUSD(spend.today.cost_usd)}</strong></div>
        <div class="stat"><span>This month</span><strong>${fmtUSD(spend.this_month.cost_usd)}</strong></div>
        <div class="stat"><span>Tokens this month</span><strong>${fmtInt(spend.this_month.input_tokens + spend.this_month.output_tokens)}</strong></div>
      </div>
      ${spend.this_month.uncertain_requests ? callout("warning", html`<strong>${fmtInt(spend.this_month.uncertain_requests)} uncertain request(s)</strong>
        this month: they may have been billed without a recorded result.`) : ""}
      <p class="muted xsmall">${spend.disclaimer || "Estimated from recorded usage; not OpenAI billing data."}</p>
    </div></section>`;
}

const DOWNLOAD_TONE = { completed: "success", failed: "danger", skipped: "muted", uncertain: "warning", expired: "warning" };
const OP_TONE = { completed: "success", failed: "danger", cancelled: "muted", recovery_needed: "warning" };

function providerCard(p) {
  const counts = p.searches || {};
  const allowance = p.allowance || {};
  return html`<section class="card" data-provider-card><header class="card-header"><h2>${icon("globe", { size: 18 })} OpenSubtitles</h2>
      ${badge(p.configured ? "Configured" : p.enabled ? "Not configured" : "Disabled", p.configured ? "success" : "muted", "", "badge-dot")}</header>
    <div class="card-body">
    ${p.configured ? html`<div class="stat-row">
        <a class="stat" href="#/library?provider_match=1" title="Items with a recommended PT-BR result (search not expired)"><span>PT-BR matches</span><strong data-stat="provider_match">${fmtInt(counts.match)}</strong></a>
        <div class="stat"><span>Need a choice</span><strong>${fmtInt(counts.ambiguous)}</strong></div>
        <div class="stat"><span>No result</span><strong>${fmtInt(counts.none)}</strong></div>
        <div class="stat"><span>Search failed</span><strong>${fmtInt(counts.error)}</strong></div>
        <div class="stat"><span>Expired</span><strong>${fmtInt(counts.expired)}</strong></div>
        <div class="stat stat-accent"><span>Downloads left</span><strong data-stat="allowance">${allowance.known ? fmtInt(allowance.remaining) : "unknown"}</strong>
          <small>${allowance.updated_at ? `reported ${fmtRelative(allowance.updated_at)}` : "not reported yet"}</small></div>
      </div>
      <p class="muted xsmall">Search outcomes are stored results. A failed or missing search does not mean no subtitle exists.</p>
      ${p.last_error ? callout("warning", html`<strong>Last provider error:</strong> ${p.last_error}`) : ""}
      <h3 class="subhead">Recent downloads</h3>
      ${p.recent_downloads?.length ? html`<ul class="plain-list">${p.recent_downloads.map((d) => html`<li>
          ${badge(humanize(d.status), DOWNLOAD_TONE[d.status] || "muted")} <span class="wrap">${d.label}</span>
          <div class="cell-sub">${d.language}${d.variant ? ` · ${d.variant}` : ""} · ${fmtRelative(d.updated_at)}
          ${d.job_id ? html` · <a href="#/jobs/${d.job_id}">job #${d.job_id}</a>` : ""}</div></li>`)}</ul>`
        : html`<p class="empty-inline">No downloads yet.</p>`}`
      : html`<p class="small">Set <code>ST_OPENSUBTITLES_API_KEY</code> (and optionally an account) on the server
        to search and download subtitles. Coverage and translation work without it.</p>`}
    </div></section>`;
}

function changesCard(ops, errors) {
  return html`<section class="card"><header class="card-header"><h2>${icon("history", { size: 18 })} Changes &amp; errors</h2></header>
    <div class="card-body">
      <h3 class="subhead">Subtitle changes (timing and restores)</h3>
      ${ops?.length ? html`<ul class="plain-list">${ops.map((op) => html`<li>
          ${badge(humanize(op.status), OP_TONE[op.status] || "info")}
          ${op.kind === "timing_adjust" ? `Timing ${fmtOffset(op.offset_ms)}` : "Restore"} · <code>${op.filename}</code>
          <div class="cell-sub">${fmtRelative(op.created_at)}${op.job_id ? html` · <a href="#/jobs/${op.job_id}">job #${op.job_id}</a>` : ""}</div></li>`)}</ul>`
        : html`<p class="empty-inline">No subtitle files changed yet. Every change keeps a verified backup.</p>`}
      <h3 class="subhead">Recent errors</h3>
      ${errors.length ? html`<ul class="error-list">${errors.map((e) => html`<li>
          <a href="#/jobs/${e.job_id}">#${e.job_id}</a> <span class="muted small">${fmtRelative(e.ts)}</span>
          <div class="small wrap text-danger">${e.message}</div></li>`)}</ul>` : html`<p class="empty-inline">No recent errors.</p>`}
    </div></section>`;
}

function render(data) {
  const storage = data.storage;
  return html`
    ${pageHeader({
      title: "Dashboard",
      description: "Brazilian Portuguese subtitle coverage, recommended actions and recent activity across your libraries.",
      actions: html`<a class="btn" href="#/jobs">${icon("jobs", { size: 16 })} Jobs</a>
        <a class="btn btn-primary" href="#/library">${icon("library", { size: 16 })} Open library</a>`,
    })}
    ${!storage.ok ? callout("danger", html`<strong>Media storage unavailable.</strong> ${storage.message}
      NAS-dependent actions are disabled; inventories below are shown as stale.`) : ""}
    ${kpis(data)}
    <div class="dash-row">${data.libraries.length ? data.libraries.map(libraryCard)
      : html`<section class="card">${emptyState("No libraries configured", "Configure ST_MOVIES_ROOT and ST_TV_ROOT on the server.")}</section>`}</div>
    <div class="dash-row-wide">${activityCard(data)}${servicesCard(data)}</div>
    <div class="dash-row-3">
      ${data.provider ? providerCard(data.provider) : ""}
      ${spendingCard(data.spending)}
      ${changesCard(data.subtitle_operations, data.recent_errors)}
    </div>
    <p class="version-line">Version ${data.version} · updated <time>${fmtDate(Date.now() / 1000)}</time></p>`;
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
