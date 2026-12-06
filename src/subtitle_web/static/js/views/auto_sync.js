// Auto Sync (FFsubsync, local only): reference choice, analysis job with progress,
// honest result review (raw score shown as raw), download of the synchronized copy,
// batch analysis and per-item review. Replacing a library file always goes through
// a server plan and explicit confirmation (backup first).
import { api } from "../api.js";
import {
  badge, callout, confirmPlan, emptyState, errorBox, fmtOffset, fmtTime, loadingState, openModal, pageToken,
  progressBar, toast,
} from "../components.js";
import { $, fmtDate, fmtDuration, fmtInt, fmtRelative, html, on, randomKey, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { timingDialog } from "./subtitle_tools.js";

export const OUTCOME = {
  candidate: ["Synchronization candidate available", "success", "checkCircle"],
  in_sync: ["Already approximately synchronized", "info", "check"],
  low_quality: ["Low-quality alignment", "warning", "alert"],
  ambiguous: ["Ambiguous alignment", "warning", "alert"],
  insufficient: ["Insufficient speech or reference data", "muted", "info"],
  unsupported: ["Unsupported input", "muted", "info"],
  needs_choice: ["Reference must be chosen individually", "violet", "info"],
  failed: ["Analysis failed", "danger", "xCircle"],
  cancelled: ["Cancelled", "muted", "stop"],
};
const LIVE = new Set(["pending", "running"]);

export function outcomeBadge(analysis) {
  if (analysis.status === "running") return badge("Analyzing…", "info", "", "badge-dot");
  const [label, tone] = OUTCOME[analysis.outcome] || [analysis.outcome_label || "Unknown", "muted"];
  return badge(label, tone, "", "badge-dot");
}

const pct = (value) => (value === null || value === undefined ? "—" : `${Math.round(value * 100)}%`);

// v1.4.0: localized consistency, judged by the server separately from the global alignment.
export const LOCAL = {
  consistent: ["Locally consistent", "success", "Consistent"],
  mismatch: ["Potential localized mismatch", "danger", "Potential mismatch"],
  ambiguous: ["Ambiguous localized evidence", "warning", "Ambiguous"],
  insufficient: ["Insufficient localized evidence", "muted", "Insufficient evidence"],
  not_evaluated: ["Localized verification not performed", "muted", "Not evaluated"],
};

/** h:mm:ss on the video timeline. */
const clock = (ms) => {
  const v = Math.max(0, Math.floor((ms || 0) / 1000));
  return `${Math.floor(v / 3600)}:${String(Math.floor((v % 3600) / 60)).padStart(2, "0")}:${String(v % 60).padStart(2, "0")}`;
};

/** The localized check describes an accepted alignment; a rejected one is not explained by it. */
const localizedShown = (a) => Boolean(a.localized) && (a.outcome === "candidate" || a.outcome === "in_sync");

export function localizedBadge(a) {
  if (!localizedShown(a)) return "";
  const [label, tone] = LOCAL[a.localized.status] || [a.localized.label, "muted"];
  return badge(label, tone, "", "badge-dot");
}

/** What the result allows, as the server decided it: [text, tone]. */
export function reviewState(a) {
  const tier = a.review?.tier;
  if (a.status === "applied") return ["Applied", "success"];
  if (a.review?.speech_blocked && !a.expired) return ["Replacement not offered", "danger"];
  if (!tier) return [a.outcome === "in_sync" ? "Nothing to apply" : "Not applicable", "muted"];
  if (a.current?.changed || a.expired || a.status !== "finished") return ["Not applicable now", "muted"];
  if (tier === "ordinary") return [a.localized ? "Eligible for batch approval" : "Eligible for approval", "success"];
  if (tier === "individual") return ["Individual review required", "warning"];
  return a.localized?.status === "mismatch" ? ["Replacement not offered", "danger"] : ["Analyze again", "muted"];
}

function sectionDetail(s) {
  const dev = s.deviation_seconds;
  return html`<dl class="kv small" data-loc-detail="${s.index}">
    <dt>Section</dt><dd>${s.index} · entries ${s.first_entry}–${s.last_entry}</dd>
    <dt>Video time</dt><dd class="mono">${clock(s.start_ms)} – ${clock(s.end_ms)}</dd>
    <dt>Result</dt><dd>${badge(LOCAL[s.status][2], LOCAL[s.status][1])} ${s.reason}</dd>
    ${dev !== null && dev !== undefined ? html`<dt>Local deviation</dt><dd>fits the speech best ${Math.abs(dev).toFixed(1)} s
      ${dev > 0 ? "later" : "earlier"} than the correction</dd>` : ""}
    ${s.subtitle_seconds !== null && s.subtitle_seconds !== undefined ? html`<dt>Speech evidence</dt><dd>${s.speech_seconds ?? "—"} s of
      detected speech under ${s.subtitle_seconds} s of subtitle time</dd>` : ""}
    ${s.checkpoint_ms !== null && s.checkpoint_ms !== undefined ? html`<dt>Playback checkpoint</dt><dd><strong class="mono">${clock(s.checkpoint_ms)}</strong>
      <span class="muted">(watch from here with the synchronized copy)</span></dd>` : ""}
  </dl>`;
}

/** Sections of the subtitle on the video timeline: colour, pattern and text for each result. */
function localizedTimeline(a) {
  const sections = a.localized?.sections || [];
  if (!sections.length) return "";
  const end = Math.max((a.media?.duration || 0) * 1000, ...sections.map((s) => s.end_ms)) || 1;
  const x = (ms) => Math.min(100, Math.max(0, (ms / end) * 100)).toFixed(3);
  const present = Object.keys(LOCAL).filter((k) => sections.some((s) => s.status === k));
  return html`<div class="loc-timeline" data-loc-timeline>
    <div class="loc-track" role="group" aria-label="Localized consistency of ${sections.length} subtitle sections on the video timeline">
      ${sections.map((s) => html`<button type="button" class="loc-seg loc-${s.status}" data-loc-section="${s.index}" aria-pressed="false"
        data-x="${x(s.start_ms)}" data-w="${Math.max(0.4, x(s.end_ms) - x(s.start_ms)).toFixed(3)}"
        aria-label="Section ${s.index}, ${clock(s.start_ms)} to ${clock(s.end_ms)}: ${LOCAL[s.status][2]}"
        title="${clock(s.start_ms)}–${clock(s.end_ms)} · ${LOCAL[s.status][2]}"></button>`)}</div>
    <div class="loc-axis small muted"><span>0:00:00</span><span>${clock(end / 2)}</span><span>${clock(end)}</span></div>
    <ul class="loc-legend xsmall">${present.map((k) => html`<li><span class="loc-swatch loc-${k}" aria-hidden="true"></span>${LOCAL[k][2]}
      (${sections.filter((s) => s.status === k).length})</li>`)}
      <li><span class="loc-swatch loc-gap" aria-hidden="true"></span>No subtitle entries</li></ul>
  </div>`;
}

/** Localized consistency: summary, timeline, problem sections and their details. */
export function localizedPanel(a) {
  const l = a.localized;
  if (!localizedShown(a)) return "";
  const problems = (l.sections || []).filter((s) => s.status === "mismatch" || s.status === "ambiguous");
  const first = problems[0] || (l.sections || []).find((s) => s.status === "insufficient");
  return html`<section class="stack-sm loc-panel" data-localized data-loc-status="${l.status}" aria-labelledby="loc-title-${a.analysis_id}">
    <div class="section-head"><h3 id="loc-title-${a.analysis_id}">Localized consistency</h3>${localizedBadge(a)}</div>
    <p class="small">${l.summary}</p>
    ${localizedTimeline(a)}
    ${l.sections?.length ? html`<div class="loc-detail" data-loc-details aria-live="polite">${first ? sectionDetail(first)
      : html`<p class="small muted">Select a section of the timeline to see its details.</p>`}</div>` : ""}
    ${problems.length ? html`<details class="refine" data-loc-problems><summary>${problems.length} section(s) to check in playback</summary>
      <ul class="plain-list small">${problems.map((s) => html`<li><button type="button" class="btn btn-xs btn-ghost" data-loc-section="${s.index}">
        ${clock(s.start_ms)} – ${clock(s.end_ms)}</button> ${LOCAL[s.status][2]}${s.deviation_seconds !== null && s.deviation_seconds !== undefined
          ? ` · fits ${Math.abs(s.deviation_seconds).toFixed(1)} s ${s.deviation_seconds > 0 ? "later" : "earlier"}` : ""}</li>`)}</ul></details>` : ""}
    <p class="muted xsmall">Each section (about 5% of the entries) is aligned on its own against the detected speech. This checks
      timing patterns, not what is said, and a consistent result does not guarantee perfect playback.</p>
  </section>`;
}

/** Section details follow clicks on the timeline (or the problem list), inside ``root``. */
export function bindLocalized(root, getAnalysis) {
  return on(root, "click", "[data-loc-section]", (_ev, el) => {
    const a = getAnalysis();
    const s = a?.localized?.sections?.find((x) => String(x.index) === el.dataset.locSection);
    const box = root.querySelector("[data-loc-details]");
    if (!s || !box) return;
    setHTML(box, sectionDetail(s));
    root.querySelectorAll(".loc-seg[aria-pressed]").forEach((b) => b.setAttribute("aria-pressed", "false"));
    root.querySelector(`.loc-seg[data-loc-section="${s.index}"]`)?.setAttribute("aria-pressed", "true");
  });
}

/** What the localized assessment requires before replacement (server decision). */
function reviewCallout(a) {
  const r = a.review || {};
  if (a.status !== "finished" || !r.tier || r.tier === "ordinary" || r.speech_blocked) return "";
  if (r.tier === "individual") {
    return callout("warning", html`<strong>Individual review required.</strong> ${a.localized?.summary || ""}
      Preview and download are available; replacing the subtitle needs an explicit acknowledgment, one result at a time.
      Check it in playback.`);
  }
  if (a.localized?.status === "mismatch") {
    return callout("danger", html`<strong>Replacement not offered.</strong> Part of the subtitle may need a different correction
      (potential localized mismatch). Download the copy to inspect the marked sections in playback, try another reference, or adjust
      the timing manually.`);
  }
  return callout("warning", html`<strong>Fresh analysis required.</strong> ${r.reason}`);
}

// v1.4.1: Advanced Speech Verification (whisper.cpp on six samples; English dialogue only).
export const SPEECH = {
  supported: ["Supported by sampled dialogue", "success"],
  mismatch: ["Potential textual timing mismatch", "danger"],
  insufficient: ["Insufficient evidence", "muted"],
  unsupported: ["Unsupported", "muted"],
  not_evaluated: ["Not evaluated", "muted"],
  failed: ["Verification failed", "warning"],
  cancelled: ["Verification cancelled", "muted"],
};
const WINDOW_STATE = {
  consistent: ["Consistent", "success"],
  mismatch: ["Potential mismatch", "danger"],
  insufficient: ["Insufficient", "muted"],
};

/** The speech section applies to accepted video-audio candidates and to anything already verified. */
const speechShown = (a) => a.method === "audio" && a.speech
  && (a.outcome === "candidate" || a.speech.latest || a.speech.last_attempt);

export function speechBadge(a) {
  if (!speechShown(a)) return "";
  const [label, tone] = SPEECH[a.speech.result] || [a.speech.label, "muted"];
  return badge(label, tone, "", "badge-dot");
}

/** "Analyzing audio sample 3 of 6" from the job's current item. */
const speechStep = (text) => {
  const step = String(text || "").split(" — ").pop();
  return step ? step[0].toUpperCase() + step.slice(1) : "Waiting for the worker…";
};

/** Six sampled windows on the video timeline: colour, pattern and text for each. */
function speechTimeline(a, v) {
  const windows = v.windows || [];
  if (!windows.length) return "";
  const end = Math.max((a.media?.duration || 0) * 1000, ...windows.map((w) => w.end_ms)) || 1;
  const x = (ms) => Math.min(100, Math.max(0, (ms / end) * 100)).toFixed(3);
  return html`<div class="loc-timeline" data-speech-timeline>
    <div class="loc-track" role="list" aria-label="${windows.length} sampled parts of the audio on the video timeline">
      ${windows.map((w) => html`<span role="listitem" class="loc-seg spv-seg loc-${w.state === "consistent" ? "consistent" : w.state}"
        data-x="${x(w.start_ms)}" data-w="${Math.max(0.8, x(w.end_ms) - x(w.start_ms)).toFixed(3)}"
        aria-label="Sample ${w.index}, ${clock(w.start_ms)}: ${WINDOW_STATE[w.state]?.[0] || w.state}"
        title="Sample ${w.index} · ${clock(w.start_ms)} · ${WINDOW_STATE[w.state]?.[0] || w.state}"></span>`)}</div>
    <div class="loc-axis small muted"><span>0:00:00</span><span>${clock(end / 2)}</span><span>${clock(end)}</span></div>
    <ul class="loc-legend xsmall">${Object.keys(WINDOW_STATE).filter((k) => windows.some((w) => w.state === k))
      .map((k) => html`<li><span class="loc-swatch loc-${k}" aria-hidden="true"></span>${WINDOW_STATE[k][0]}
        (${windows.filter((w) => w.state === k).length})</li>`)}
      <li><span class="loc-swatch loc-gap" aria-hidden="true"></span>Not sampled</li></ul>
  </div>`;
}

function speechWindowsTable(v) {
  const windows = v.windows || [];
  if (!windows.length) return "";
  return html`<div class="table-wrap" tabindex="0" role="region" aria-label="Sampled parts">
    <table class="table compact table-cards" data-speech-windows>
    <thead><tr><th class="num">#</th><th>Video time</th><th>Result</th><th class="num">Matched lines</th><th>Detail</th></tr></thead>
    <tbody>${windows.map((w) => html`<tr data-speech-window="${w.index}" data-state="${w.state}">
      <td class="num muted" data-label="Sample">${w.index}</td>
      <td class="small mono nowrap" data-label="Video time">${clock(w.start_ms)} – ${clock(w.end_ms)}</td>
      <td data-label="Result">${badge(WINDOW_STATE[w.state]?.[0] || w.state, WINDOW_STATE[w.state]?.[1] || "muted")}</td>
      <td class="num small nums" data-label="Matched lines">${w.matches} of ${w.lines_in_window}</td>
      <td class="small wrap" data-label="Detail">${w.note}${w.median_s !== null && w.median_s !== undefined
        ? html` <span class="muted">(median ${w.median_s >= 0 ? "+" : ""}${w.median_s.toFixed(2)} s)</span>` : ""}</td></tr>`)}</tbody>
    </table></div>`;
}

function speechEvidence(v) {
  const groups = (v.evidence || []).filter((g) => g.lines.length);
  if (!groups.length) return "";
  return html`<details class="refine" data-speech-evidence><summary>Matched dialogue (${groups.reduce((n, g) => n + g.lines.length, 0)} lines shown)</summary>
    ${groups.map((g) => html`<h4 class="small">Sample ${g.index} · ${clock(g.start_ms)}</h4>
      <ul class="plain-list small speech-lines">${g.lines.map((l) => html`<li><span class="mono">${clock(l.expected_ms)}</span>
        ${l.subtitle} <span class="muted">· heard ${l.diff_s >= 0 ? "+" : ""}${l.diff_s.toFixed(2)} s: “${l.heard}”</span></li>`)}</ul>`)}
    <p class="muted xsmall">Kept with the result while it is stored; only these sampled lines, never a full transcript or audio.</p>
  </details>`;
}

function speechResult(a, v) {
  const c = v.counts || {};
  return html`<div class="stack-sm" data-speech-latest data-speech-result="${v.result}">
    <p class="small">${v.summary || ""}</p>
    ${c.windows !== undefined ? html`<div class="stat-row">
      <div class="stat"><span>Samples</span><strong data-stat="speech-windows">${c.windows}</strong><small>30 s each</small></div>
      <div class="stat"><span>Usable samples</span><strong data-stat="speech-usable">${c.usable ?? "—"}</strong><small>at least 2 matched lines</small></div>
      <div class="stat"><span>Matched lines</span><strong data-stat="speech-matches">${c.matches ?? "—"}</strong><small>recognized words ↔ subtitle text</small></div>
      <div class="stat"><span>Overall median</span><strong class="nums">${v.overall_median_s !== null && v.overall_median_s !== undefined
        ? `${v.overall_median_s >= 0 ? "+" : ""}${v.overall_median_s.toFixed(2)} s` : "—"}</strong><small>recognized − subtitle start</small></div>
    </div>` : ""}
    ${speechTimeline(a, v)}
    ${speechWindowsTable(v)}
    ${speechEvidence(v)}
    <details class="refine"><summary>How this was decided</summary><dl class="kv small">
      <dt>Scenario</dt><dd>${v.scenario === "indirect" ? html`PT-BR subtitle through the English reference <code>${v.reference?.filename || "—"}</code>
        (${v.reference?.relation?.reason || "same timing"})` : "English subtitle against English audio"}</dd>
      ${v.rules ? html`<dt>Rule</dt><dd>A line matches when recognized words are at least ${Math.round(v.rules.min_similarity * 100)}% similar
        within ${v.rules.horizon_seconds} s. A sample is usable with at least ${v.rules.min_window_matches} matches; a mismatch is a usable sample
        whose median is ${v.rules.max_deviation_seconds} s or more from the others; support needs ${v.rules.min_usable_supported} usable samples.</dd>` : ""}
      <dt>Model</dt><dd class="mono xsmall">${v.model || "—"}</dd>
      <dt>Runtime</dt><dd>${v.runtime || "—"}</dd>
      ${v.performance ? html`<dt>Processing</dt><dd>${v.performance.extract_seconds} s cutting samples · ${v.performance.inference_seconds ?? "—"} s transcription</dd>` : ""}
      <dt>Verified</dt><dd>${fmtRelative(v.finished_at || v.created_at)}</dd></dl></details>
  </div>`;
}

function speechReferences(e) {
  if (e.scenario !== "indirect" || !(e.references || []).length) return "";
  return html`<fieldset class="field" data-speech-refs><legend>English reference</legend>
    <p class="small muted">The PT-BR subtitle's timing is checked through an English subtitle of the same media with the same timing,
      cue for cue. Its words are matched to the English audio; translation accuracy is not checked.</p>
    <div class="choice-list" role="radiogroup" aria-label="English reference">${e.references.map((r) => html`<label class="choice"><input type="radio" name="speech-ref"
        value="${r.filename || ""}" ${r.eligible ? "" : "disabled"} ${r.filename === e.default_reference ? "checked" : ""}>
      <span><span class="choice-title">${r.filename || "Synchronized copy"}${r.translation_source ? " · translation source" : ""}</span>
        <span class="small muted">${r.reason}</span></span></label>`)}</div></fieldset>`;
}

const JOB_STATE = { pending: "Queued", running: "Running", paused: "Paused", interrupted: "Interrupted (the application restarted)" };
const jobState = (status) => JOB_STATE[status] || status;

/** Advanced Speech Verification: availability, reference, run, progress, evidence. */
export function speechPanel(a) {
  if (!speechShown(a)) return "";
  const s = a.speech;
  const e = s.eligibility;
  const avail = s.availability;
  const job = s.active_job;
  const canRun = e && avail?.available && e.eligible && e.state === "available";
  const last = s.last_attempt;
  const showLast = last && (!s.latest || last.verification_id !== s.latest.verification_id) && !job;
  return html`<section class="stack-sm loc-panel" data-speech data-speech-status="${s.result}" aria-labelledby="speech-title-${a.analysis_id}">
    <div class="section-head"><h3 id="speech-title-${a.analysis_id}">Advanced speech verification</h3>${speechBadge(a)}</div>
    ${s.blocks ? callout("danger", html`<strong>Replacement not offered.</strong> ${s.inherited
      ? "An earlier verification of this same synchronized version found a potential textual timing mismatch. "
      : ""}Recognized dialogue does not follow this synchronized version in at least one sampled part. Preview and download stay
      available; check the marked samples in playback, or adjust the timing manually.`) : ""}
    ${s.stale_reason ? callout("info", html`${s.stale_reason}. The earlier result no longer describes this version.`) : ""}
    ${job ? html`<div class="stack-sm" data-speech-progress data-job="${job.id}" data-status="${job.status}">
        <div class="progress-inline">${progressBar(0, 0, { label: "Speech verification progress", indeterminate: LIVE.has(job.status) })}
          <span data-speech-state>${jobState(job.status)}</span></div>
        <p class="small" data-speech-current aria-live="polite">${LIVE.has(job.status) ? speechStep(job.progress)
          : "Resume it or cancel it from the job page; replacement stays unavailable until it is finished."}</p>
        <div><button type="button" class="btn btn-sm btn-danger" data-speech-cancel="${job.id}">${icon("stop", { size: 14 })} Cancel verification</button>
          <a class="btn btn-sm btn-ghost" href="#/jobs/${job.id}">Job #${job.id}</a></div></div>` : ""}
    ${s.latest && !job ? speechResult(a, s.latest) : ""}
    ${showLast ? callout(last.status === "failed" ? "warning" : "info", html`Last attempt: ${SPEECH[last.result]?.[0] || last.label}${last.message
      ? html` — ${last.message}` : ""}. ${s.latest ? "The result above still applies." : ""}`) : ""}
    ${e && !job ? html`<div class="stack-sm" data-speech-run>
        ${avail && !avail.available ? html`<p class="small muted" data-speech-availability>${avail.enabled
          ? `Unavailable: ${avail.reason || "the speech worker is not ready"}.` : "Not enabled on this server."}</p>` : ""}
        ${e.state !== "available" && e.reason ? html`<p class="small ${e.state === "unsupported" ? "muted" : ""}" data-speech-eligibility>${e.reason}.</p>` : ""}
        ${e.eligible ? speechReferences(e) : ""}
        ${avail?.enabled && e.eligible ? html`<div class="form-actions"><button type="button" class="btn" data-speech-run-btn
            ${canRun ? "" : "disabled"}>${icon("play", { size: 16 })} ${s.latest ? "Run advanced verification again" : "Run advanced verification"}</button>
          <span class="muted xsmall">Local · whisper.cpp · six 30-second samples · a few minutes</span></div>` : ""}
      </div>` : ""}
    ${!e && !job ? html`<p class="muted xsmall">Open this subtitle's Auto Sync to run the verification.</p>` : ""}
    <p class="muted xsmall">Recognizes English speech in six sampled parts and checks that matching subtitle lines start at the same
      time. It never changes the correction. A potential mismatch blocks replacement; a supportive result does not approve, unblock or
      make anything eligible for batch approval, and it is not proof that every line is in sync.</p>
  </section>`;
}

/** Run, cancel and follow verifications inside ``root``; ``reload()`` fetches and re-renders the analysis. */
export function bindSpeech(root, getAnalysis, reload) {
  let timer = null;
  const follow = () => {
    clearTimeout(timer);
    const box = root.querySelector("[data-speech-progress]");
    // Only a queued or running verification moves; a paused or interrupted one waits for the user.
    if (!box || !root.isConnected || !LIVE.has(box.dataset.status)) return;
    timer = setTimeout(async () => {
      if (!root.isConnected) return;
      try {
        const job = await api.get(`/api/jobs/${box.dataset.job}`);
        if (LIVE.has(job.status) && !job.control) {
          const current = root.querySelector("[data-speech-current]");
          const state = root.querySelector("[data-speech-state]");
          if (current) current.textContent = speechStep(job.current_item);
          if (state) state.textContent = jobState(job.status);
          follow();
          return;
        }
        await reload();
      } catch {
        timer = setTimeout(follow, 3000);
        return;
      }
      follow();
    }, 1500);
  };
  const offs = [
    on(root, "click", "[data-speech-run-btn]", async (_ev, el) => {
      const a = getAnalysis();
      if (!a || el.getAttribute("aria-disabled") === "true") return;
      el.setAttribute("aria-disabled", "true");
      const ref = root.querySelector("input[name=speech-ref]:checked");
      const body = { idempotency_key: randomKey() };
      if (a.speech?.eligibility?.scenario === "indirect") body.reference = ref ? ref.value : null;
      try {
        await api.post(`/api/sync/analyses/${a.analysis_id}/speech-verification`, body);
        toast("Advanced speech verification started", "info");
        await reload();
        follow();
      } catch (error) {
        toast(error.message, "danger");
        el.removeAttribute("aria-disabled");
      }
    }),
    on(root, "click", "[data-speech-cancel]", async (_ev, el) => {
      if (el.getAttribute("aria-disabled") === "true") return;
      el.setAttribute("aria-disabled", "true");
      try {
        await api.post(`/api/jobs/${el.dataset.speechCancel}/cancel`, {});
      } catch (error) {
        toast(error.message, "danger");
        el.removeAttribute("aria-disabled");
      }
    }),
  ];
  follow();
  return { follow, off: () => { clearTimeout(timer); offs.forEach((o) => o()); } };
}

function speedText(a) {
  if (!a.scale || Math.abs(a.scale - 1) < 1e-12) return ["No change", "no frame-rate correction"];
  const detail = (a.scale_label || "").match(/\((.*)\)/);
  return [`×${a.scale.toFixed(6)}`, detail ? detail[1] : "frame-rate correction"];
}

function sectionOf(index, total) {
  if (!total || index <= Math.ceil(total / 3)) return "Beginning";
  if (index > Math.floor((2 * total) / 3)) return "End";
  return "Middle";
}

/** Original vs synchronized timestamps for representative entries (beginning, middle, end). */
export function syncSamplesTable(analysis) {
  const samples = analysis.samples || [];
  if (!samples.length) return "";
  const total = analysis.timing?.entries || samples[samples.length - 1].index;
  let last = "";
  // The preview scrolls on its own: focusable, so the keyboard can scroll it too.
  return html`<div class="table-wrap plan-table" tabindex="0" role="region" aria-label="Timing preview" data-sync-preview>
    <table class="table compact table-cards" data-sync-samples>
    <thead><tr><th class="num">#</th><th>Original</th><th>Synchronized</th><th class="num">Moved</th><th>Text</th></tr></thead>
    <tbody>${samples.map((e) => {
      const section = sectionOf(e.index, total);
      const head = section !== last ? html`<tr class="table-section"><th colspan="5" scope="rowgroup">${section}</th></tr>` : "";
      last = section;
      return html`${head}<tr class="${e.clamped ? "row-warn" : ""}">
        <td class="num muted" data-label="Entry">${e.index}</td>
        <td class="small mono nowrap" data-label="Original">${fmtTime(e.original_start)} → ${fmtTime(e.original_end)}</td>
        <td class="small mono nowrap" data-label="Synchronized"><strong>${fmtTime(e.adjusted_start)} → ${fmtTime(e.adjusted_end)}</strong>
          ${e.clamped ? badge("clamped", "warning", "Started before 00:00:00,000; starts at zero, end kept") : ""}</td>
        <td class="num small mono nowrap" data-label="Moved">${fmtOffset(e.adjusted_start - e.original_start)}</td>
        <td class="small wrap" data-label="Text">${e.text}</td></tr>`;
    })}</tbody></table></div>`;
}

/** Audio analyses since v1.3.1 are judged on the speech under the subtitles and on sections (docs/auto-sync.md). */
const sectionAudio = (a) => a.method === "audio" && a.evidence?.overlap_seconds !== undefined && a.evidence?.overlap_seconds !== null;

/** How each third of the subtitle, aligned on its own, relates to the correction and to the others. */
function sectionChecks(a) {
  const parts = a.evidence?.sections || [];
  const edges = parts.map((s) => s.edge_offset_seconds);
  const measured = edges.length > 1 && edges.every((e) => e !== null && e !== undefined);
  const sorted = measured ? [...edges].sort((x, y) => x - y) : [];
  const spread = measured ? sorted[sorted.length - 1] - sorted[0] : 0;
  const median = measured ? sorted[Math.floor(sorted.length / 2)] : 0;
  const middle = measured ? parts[edges.indexOf(median)].section : "";
  const apart = measured && spread * 1000 > a.max_edge_spread_ms;
  const farthest = apart ? Math.max(...edges.map((e) => Math.abs(e - median))) : 0;
  return parts.map((s) => {
    const delta = Math.round(s.best_offset_seconds * 1000) - a.offset_ms;
    const kept = s.retained !== null && s.retained !== undefined && s.retained >= a.min_section_retained;
    const lag = measured ? s.edge_offset_seconds - median : 0;
    const outlier = apart && lag !== 0 && Math.abs(lag) === farthest;
    const text = s.retained === null || s.retained === undefined
      ? (s.speech_seconds_at_best ? "fits no offset better than unrelated ones" : "no speech detected under it")
      : !kept ? `fits better ${(Math.abs(delta) / 1000).toFixed(2)} s ${delta > 0 ? "later" : "earlier"}`
        : outlier ? `lines up ${Math.abs(lag).toFixed(2)} s ${lag > 0 ? "later" : "earlier"} than the ${middle}`
          : "agrees";
    return { section: s.section, agrees: kept && !outlier, text };
  });
}

function sectionSummary(a) {
  const checks = sectionChecks(a);
  if (!checks.length) return ["Not measured", false];
  const off = checks.filter((c) => !c.agrees);
  if (!off.length) return ["All three agree", true];
  const name = off[0].section[0].toUpperCase() + off[0].section.slice(1);
  return [`${name} ${off[0].text}`, false];
}

function evidenceDetails(a) {
  const ev = a.evidence || {};
  const audio = a.method === "audio";
  const sectioned = sectionAudio(a);
  const shorter = Math.min(ev.subtitle_seconds_in_range ?? 0, ev.reference_speech_seconds ?? 0);
  return html`<details class="refine" data-sync-evidence><summary>Evidence details</summary>
    <dl class="kv small">
      <dt>Method</dt><dd>${a.method_label}${audio ? " · WebRTC voice activity detection" : ""}</dd>
      <dt>Reference</dt><dd>${a.reference?.label || "—"}</dd>
      <dt>Engine</dt><dd>${a.engine || "FFsubsync"} ${a.engine_version || ""}${a.engine_seconds ? ` · ${a.engine_seconds} s` : ""}</dd>
      <dt>${audio ? "Speech detected" : "Reference subtitle time"}</dt><dd>${ev.reference_speech_seconds ?? "—"} s of ${ev.reference_seconds ?? "—"} s
        (${pct(ev.reference_speech_fraction)})</dd>
      <dt>Subtitle display time</dt><dd>${ev.subtitle_seconds ?? "—"} s</dd>
      ${sectioned ? html`<dt>Speech under the subtitles</dt><dd>${ev.overlap_seconds_before} s → ${ev.overlap_seconds} s
          <span class="muted">(before → after; after = ${pct(shorter ? ev.overlap_seconds / shorter : null)} of the shorter of detected speech and subtitle time; at least 50% required)</span></dd>
        <dt>Agreement</dt><dd data-sync-agreement>${a.agreement ?? "—"} <span class="muted">(measured against the largest overlap the detected speech allows;
          0 = what unrelated timing overlaps by chance, 1 = complete; at least 0.4 required)</span></dd>
        <dt>Beginning · middle · end</dt><dd data-sync-sections>${sectionChecks(a).map((c, i) => html`${i ? " · " : ""}${c.section} ${c.text}`)}
          <span class="muted">(each third of the subtitle aligned on its own: within ${(a.section_tolerance_ms / 1000).toFixed(1)} s of the
          correction it must keep ${Math.round(a.min_section_retained * 100)}% of its best fit, so no other offset fits it clearly better, and the
          three must line up with the start of the speech within ${(a.max_edge_spread_ms / 1000).toFixed(1)} s of each other)</span></dd>
        <dt>Subtitle time on detected speech</dt><dd>${pct(ev.overlap_before)} → ${pct(ev.overlap_after)}
          <span class="muted">(limited by how much of the dialogue the detector recognizes; not used for the decision)</span></dd>
        <dt>Peak margin</dt><dd>${ev.peak_margin ?? "—"} <span class="muted">(best alignment against the best one more than 2 s away; shown for
          information: subtitles that stay on screen after the speech flatten the peak, so the sections are checked instead)</span></dd>`
      : html`<dt>Overlap before → after</dt><dd>${pct(ev.overlap_before)} → ${pct(ev.overlap_after)}</dd>
        <dt>Chance-corrected agreement</dt><dd>${a.agreement ?? "—"} <span class="muted">(0 = what unrelated timing overlaps by chance, 1 = complete; at least 0.4 required)</span></dd>
        <dt>Peak margin</dt><dd>${ev.peak_margin ?? "—"} <span class="muted">(best alignment against the best one more than 2 s away; at least 2 required)</span></dd>`}
      <dt>Raw FFsubsync score</dt><dd class="nums">${a.score !== null && a.score !== undefined ? fmtInt(Math.round(a.score)) : "—"}
        <span class="muted">(correlation sum of 10 ms samples; not a probability or a confidence)</span></dd>
      <dt>Runner-up / median score</dt><dd class="nums">${ev.runner_up_score !== null && ev.runner_up_score !== undefined ? fmtInt(Math.round(ev.runner_up_score)) : "—"} /
        ${ev.median_score !== null && ev.median_score !== undefined ? fmtInt(Math.round(ev.median_score)) : "—"}</dd>
      <dt>Output cross-check</dt><dd>${a.crosscheck?.ok === true ? "FFsubsync's own output matches the computed correction"
        : a.crosscheck?.note || "—"}</dd>
      ${a.media?.duration ? html`<dt>Video</dt><dd>${fmtDuration(a.media.duration)} · ${(a.media.format || []).join(", ")}</dd>` : ""}
    </dl></details>`;
}

/** The analysis result: classification, measured correction, evidence and preview. */
export function syncResult(a) {
  if (a.status === "running") return loadingState("Analyzing…");
  const [, tone] = OUTCOME[a.outcome] || ["", "muted"];
  const ev = a.evidence || {};
  const measured = a.offset_ms !== null && a.offset_ms !== undefined;
  // A weak result still shows what FFsubsync found, never as a recommendation.
  const weak = a.outcome === "low_quality" || a.outcome === "ambiguous";
  const [speed, speedNote] = speedText(a);
  const d = a.displacement_ms || {};
  const reasonTone = { candidate: "success", in_sync: "info", failed: "danger", low_quality: "warning", ambiguous: "warning" }[a.outcome] || "info";
  return html`<div class="stack-sm" data-sync-result data-outcome="${a.outcome}">
    <div class="results-meta">${localizedShown(a) ? html`<span class="muted small">Global</span>` : html`<span class="visually-hidden">Global alignment:</span>`}${outcomeBadge(a)}
      ${localizedShown(a) && measured ? html`<span class="muted small">Localized</span>${localizedBadge(a)}` : ""}
      ${speechShown(a) && measured && a.speech.result !== "not_evaluated" ? html`<span class="muted small">Speech</span>${speechBadge(a)}` : ""}
      ${a.status === "applied" ? badge("Applied", "success") : ""}
      ${a.status === "discarded" ? badge("Discarded", "muted") : ""}
      ${a.expired ? badge("Expired: analyze again", "warning") : ""}
      <span class="muted small">Analyzed ${fmtRelative(a.finished_at || a.created_at)} · ${a.method_label}
        ${a.timing?.entries ? ` · ${fmtInt(a.timing.entries)} entries` : ""}
        ${a.engine_seconds !== null && a.engine_seconds !== undefined ? ` · processed in ${a.engine_seconds} s` : ""}
        ${!a.expired && a.has_candidate ? html` · kept until ${fmtDate(a.expires_at)}` : ""}</span></div>
    ${a.current?.changed ? callout("warning", html`${a.current.reason}. This result can no longer be applied.`) : ""}
    ${a.outcome !== "candidate" && (a.reasons?.length || a.message)
      ? callout(reasonTone === "success" ? "info" : reasonTone, a.reasons?.length > 1
        ? html`<ul class="sync-reasons">${a.reasons.map((r) => html`<li>${r}</li>`)}</ul>` : a.reasons?.[0] || a.message) : ""}
    ${measured ? html`<div class="stat-row" data-sync-stats>
        <div class="stat ${a.outcome === "candidate" && a.review?.tier !== "blocked" ? "stat-accent" : ""}"><span>Offset</span><strong data-stat="offset">${fmtOffset(a.offset_ms)}</strong>
          <small>${weak ? "best alignment found; not recommended"
            : a.offset_ms > 0 ? "subtitles later (delay)" : a.offset_ms < 0 ? "subtitles earlier (advance)" : "no shift"}</small></div>
        <div class="stat"><span>Speed</span><strong data-stat="scale">${speed}</strong><small>${speedNote}</small></div>
        ${sectionAudio(a) ? html`<div class="stat"><span>Agreement</span><strong data-stat="agreement">${a.agreement ?? "—"}</strong>
            <small>with detected speech; 0 = chance, 1 = complete</small></div>
          <div class="stat"><span>Beginning · middle · end</span><strong data-stat="sections">${sectionSummary(a)[0]}</strong>
            <small>each third aligned on its own</small></div>`
        : html`<div class="stat"><span>${a.method === "audio" ? "Overlap with speech" : "Overlap with reference"}</span>
            <strong>${pct(ev.overlap_before)} → ${pct(ev.overlap_after)}</strong><small>of subtitle time, before → after</small></div>
          <div class="stat"><span>Peak margin</span><strong>${ev.peak_margin ?? "—"}</strong><small>best vs. next-best alignment</small></div>`}
        ${localizedShown(a) ? html`<div class="stat"><span>Localized consistency</span><strong data-stat="localized">${LOCAL[a.localized.status]?.[2] || "—"}</strong>
            <small>${a.localized.measured !== undefined ? `${a.localized.measured} of ${a.localized.windows} parts measured` : "analyze again"}</small></div>` : ""}
        <div class="stat"><span>Raw score</span><strong class="nums">${a.score !== null && a.score !== undefined ? fmtInt(Math.round(a.score)) : "—"}</strong>
          <small>FFsubsync; not a probability</small></div></div>` : ""}
    ${measured && Object.keys(d).length ? html`<p class="small" data-sync-displacement>
        <strong>${weak ? "Best alignment found (not recommended):" : "Correction:"}</strong>
        beginning ${fmtOffset(d.beginning)} · middle ${fmtOffset(d.middle)} · end ${fmtOffset(d.end)}</p>` : ""}
    ${(a.warnings || []).map((w) => callout("warning", w))}
    ${measured && localizedShown(a) ? html`${reviewCallout(a)}${localizedPanel(a)}` : ""}
    ${measured ? speechPanel(a) : ""}
    ${a.outcome === "candidate" || a.outcome === "in_sync" || a.outcome === "low_quality" || a.outcome === "ambiguous"
      ? html`<div><div class="section-head"><h3>${weak ? "Preview of the rejected alignment" : "Preview"}</h3><span class="preview-note">${icon("eye", { size: 14 })}
          Read-only: the library file is unchanged</span></div>${syncSamplesTable(a)}
          <p class="muted xsmall">Computed timestamps for representative entries. A preview does not prove the subtitles match the
          dialogue: play the video with the downloaded or applied copy to confirm.</p>
          ${a.outcome === "candidate" || a.outcome === "in_sync" ? html`<p class="muted xsmall" data-sync-local-note>One correction
          applies to the whole subtitle. A part that needs a different one, such as the last minutes of a different cut, can pass
          this check: in playback, check the beginning, middle, end and the last minutes.</p>` : ""}</div>` : ""}
    ${measured ? evidenceDetails(a) : ""}
  </div>`;
}

function referenceChoices(sources) {
  const choices = [];
  for (const video of sources.videos) {
    if (video.error) {
      choices.push({ disabled: true, title: `Audio of ${video.name}`, note: video.error });
      continue;
    }
    for (const a of video.audio) {
      choices.push({
        ref: { type: "audio", video: video.name, stream: a.index },
        title: a.label,
        note: `${sources.videos.length > 1 ? `${video.name} · ` : ""}${video.duration ? fmtDuration(video.duration) : ""}${a.commentary || a.descriptive ? " · not dialogue" : ""}`,
        icon: "captions",
      });
    }
    if (!video.audio.length) choices.push({ disabled: true, title: `Audio of ${video.name}`, note: "No audio stream" });
  }
  for (const s of sources.references.external) {
    choices.push({
      ref: { type: "external", filename: s.filename },
      disabled: !s.eligible,
      title: `Subtitle ${s.filename}`,
      note: s.reason || `${s.language}${s.variant !== "standard" ? ` · ${s.variant === "sdh" ? "SDH" : s.variant}` : ""} · correctly timed reference`,
      icon: "file",
    });
  }
  for (const t of sources.references.embedded) {
    choices.push({
      ref: { type: "embedded", video: t.video, stream: t.stream },
      disabled: !t.eligible,
      title: `Embedded subtitle ${t.stream + 1}${t.language ? ` (${t.language})` : ""}${t.title ? ` “${t.title}”` : ""}`,
      note: t.reason || `${t.codec}${t.variant !== "standard" ? ` · ${t.variant}` : ""} · ${t.video}`,
      icon: "film",
    });
  }
  return choices;
}

const sameRef = (a, b) => a && b && JSON.stringify(a) === JSON.stringify(b);
const mediaTitle = (item) => (item.kind === "episode" ? `${item.show_name} ${item.episode_code || ""}`.trim() : item.title);

/** Auto Sync for one external SRT: choose a reference, analyze, review, download or apply. */
export function autoSyncDialog(item, filename, { onStarted } = {}) {
  let sources = null;
  let choices = [];
  let analysis = null;
  let jobId = null;
  let timer = null;
  let closed = false;
  let speech = null;
  const modal = openModal({
    title: "Auto Sync",
    subtitle: html`<code>${filename}</code> ${badge("Local · no OpenAI · no allowance", "muted")}`,
    wide: true,
    body: html`<div class="stack" data-auto-sync>${loadingState("Inspecting the video and references…")}</div>`,
    footer: html`<p class="footer-note"><strong>Download</strong> leaves the NAS file unchanged; <strong>Apply</strong> replaces it after a verified backup.</p>
      <button class="btn btn-ghost" data-close type="button">Close</button>
      <button class="btn btn-ghost" data-sync-manual type="button" title="Shift every timestamp by an offset you choose">${icon("clock", { size: 16 })} Adjust manually…</button>
      <button class="btn btn-ghost" data-sync-discard type="button" hidden>${icon("x", { size: 16 })} Discard result</button>
      <a class="btn" data-sync-download aria-disabled="true">${icon("download", { size: 16 })} Download synchronized copy</a>
      <button class="btn btn-primary" data-sync-apply type="button" disabled>${icon("shield", { size: 16 })} Apply with backup…</button>`,
    onClose: () => {
      closed = true;
      clearTimeout(timer);
      speech?.off();
      if (jobId && !analysis) toast(`The analysis continues in the background as job #${jobId}`, "info");
    },
  });
  const root = $("[data-auto-sync]", modal.content);
  const applyButton = $("[data-sync-apply]", modal.dialog);
  const download = $("[data-sync-download]", modal.dialog);
  const discard = $("[data-sync-discard]", modal.dialog);
  $("[data-sync-manual]", modal.dialog).addEventListener("click", () => {
    modal.close();
    timingDialog(item, filename, { onStarted });
  });

  const updateActions = () => {
    const usable = analysis && analysis.applicable && !sources?.active_operation && !analysis.speech?.active_job;
    applyButton.disabled = !usable;
    applyButton.lastChild.textContent = analysis?.individual_review ? " Review and apply with backup…" : " Apply with backup…";
    discard.hidden = !analysis || analysis.status === "running" || analysis.status === "discarded";
    if (analysis && analysis.has_candidate) {
      download.href = `/api/sync/analyses/${analysis.analysis_id}/download`;
      download.setAttribute("download", filename);
      download.removeAttribute("aria-disabled");
    } else {
      download.removeAttribute("href");
      download.setAttribute("aria-disabled", "true");
    }
  };

  // Busy buttons use aria-disabled, not disabled, so a keyboard user keeps focus on them.
  const busy = (el) => el.getAttribute("aria-disabled") === "true";
  const setBusy = (el, value) => (value ? el.setAttribute("aria-disabled", "true") : el.removeAttribute("aria-disabled"));
  // When the focused control was replaced or hidden, focus goes back to Analyze.
  const keepFocus = () => {
    const active = document.activeElement;
    if (closed || (active && active !== document.body && active !== modal.dialog)) return;
    const analyzeButton = $("[data-sync-analyze]", root);
    if (analyzeButton && !analyzeButton.disabled) analyzeButton.focus({ preventScroll: true });
  };

  const selectedRef = () => {
    const input = root.querySelector("input[name=sync-ref]:checked");
    return input ? choices[Number(input.value)]?.ref : null;
  };

  const renderResult = () => {
    const area = $("[data-sync-area]", root);
    if (!area) return;
    setHTML(area, analysis ? syncResult(analysis) : emptyState("Not analyzed yet",
      "Choose a reference and analyze. The analysis reads the video or reference locally and changes nothing.", "", "clock"));
    const analyze = $("[data-sync-analyze]", root);
    if (analyze) analyze.className = `btn ${analysis && analysis.applicable ? "" : "btn-primary"}`;
    updateActions();
  };

  const renderSources = () => {
    choices = referenceChoices(sources);
    const preferred = sources.default;
    let checked = choices.findIndex((c) => !c.disabled && sameRef(c.ref, preferred));
    const t = sources.target;
    setHTML(root, html`
      <div class="stat-row" data-sync-target>
        <div class="stat"><span>Media</span><strong>${mediaTitle(item)}</strong><small>${item.kind === "episode" ? "TV episode" : "Movie"}</small></div>
        <div class="stat"><span>Subtitle</span><strong>${sources.language.label}</strong>
          <small>${(sources.language.attributes || []).length ? `${sources.language.attributes.join(", ")} · ` : ""}${t.entries ?? "?"} entries · ${fmtInt(t.size)} B</small></div>
        <div class="stat"><span>Search range</span><strong>± ${sources.limits.max_offset_seconds} s</strong><small>constant offset</small></div>
        <div class="stat"><span>Speed corrections</span><strong>23.976 · 24 · 25</strong><small>fps; no piecewise changes</small></div>
      </div>
      ${t.error ? callout("danger", t.error) : ""}
      ${sources.active_operation ? callout("warning", `Another operation on this subtitle is ${sources.active_operation.status} (job #${sources.active_operation.job_id}).`) : ""}
      <section aria-labelledby="sync-ref-title">
        <div class="section-head"><h3 id="sync-ref-title">Reference</h3>
          <span class="muted xsmall">What the subtitle is aligned to</span></div>
        ${choices.length ? html`<div class="choice-list" role="radiogroup" aria-labelledby="sync-ref-title" data-sync-refs>
          ${choices.map((c, i) => html`<label class="choice"><input type="radio" name="sync-ref" value="${i}"
              ${c.disabled ? "disabled" : ""} ${i === checked ? "checked" : ""}>
            <span><span class="choice-title">${c.title}</span><span class="small muted">${c.note}</span></span></label>`)}
        </div>` : emptyState("No reference available", "This item has no readable audio stream and no other subtitle to align to.", "", "info")}
        ${(sources.notes || []).map((n) => html`<p class="muted small">${n}</p>`)}
        <div class="form-actions"><button type="button" class="btn btn-primary" data-sync-analyze ${checked < 0 ? "disabled" : ""}>
          ${icon("play", { size: 16 })} Analyze</button></div>
      </section>
      <section aria-labelledby="sync-result-title"><div class="section-head"><h3 id="sync-result-title">Result</h3></div>
        <div data-sync-area aria-live="polite"></div></section>
      <p class="muted xsmall">Auto Sync searches one constant offset and, when needed, one common frame-rate correction. It cannot fix
        subtitles that drift in steps (cuts, ads, a different edit). Audio results are also checked section by section, which
      can point to a part that does not follow the correction; review the preview and play the parts it marks.</p>`);
    renderResult();
  };

  const loadAnalysis = async (id) => {
    analysis = await api.get(`/api/sync/analyses/${id}`);
    if (!closed) {
      renderResult();
      speech?.follow();
    }
  };

  const poll = async () => {
    if (closed || !jobId) return;
    try {
      const job = await api.get(`/api/jobs/${jobId}`);
      if (closed) return;
      const item0 = job.items[0];
      if (LIVE.has(job.status) || job.control) {
        const area = $("[data-sync-area]", root);
        if (!$("[data-sync-progress]", area)) {
          setHTML(area, html`<div class="stack-sm" data-sync-progress>
            <div class="progress-inline">${progressBar(0, 0, { label: "Analysis progress", indeterminate: true })}
              <span data-sync-state></span></div>
            <p class="small muted" data-sync-current></p>
            <div><button type="button" class="btn btn-sm btn-danger" data-sync-cancel>${icon("stop", { size: 14 })} Cancel analysis</button>
              <a class="btn btn-sm btn-ghost" href="#/jobs/${job.id}">Job #${job.id}</a></div></div>`);
        }
        $("[data-sync-state]", area).textContent = job.status === "pending" ? "Queued" : "Analyzing";
        $("[data-sync-current]", area).textContent = job.current_item || "Waiting for the worker…";
        timer = setTimeout(poll, 1000);
        return;
      }
      const id = item0?.validation?.analysis_id;
      jobId = null;
      setBusy($("[data-sync-analyze]", root), false);
      if (id) {
        await loadAnalysis(id);
        keepFocus();
      } else {
        analysis = null;
        setHTML($("[data-sync-area]", root), job.status === "cancelled"
          ? callout("info", "The analysis was cancelled. Nothing was changed.")
          : job.status === "paused" || job.status === "interrupted"
            ? callout("warning", html`The analysis is ${job.status}${job.error ? html`: ${job.error}` : ""}. Resume it from
                <a href="#/jobs/${job.id}">job #${job.id}</a>, or analyze again. Nothing was changed.`)
            : errorBox(item0?.reason || job.error || "The analysis did not produce a result"));
        updateActions();
        keepFocus();
      }
    } catch (error) {
      if (!closed) timer = setTimeout(poll, 3000);
    }
  };

  bindLocalized(root, () => analysis);
  speech = bindSpeech(root, () => analysis, async () => {
    if (analysis && !closed) await loadAnalysis(analysis.analysis_id);
  });
  on(root, "change", "input[name=sync-ref]", () => {
    $("[data-sync-analyze]", root).disabled = !selectedRef();
  });
  on(root, "click", "[data-sync-analyze]", async (_ev, el) => {
    const reference = selectedRef();
    if (!reference || busy(el)) return;
    setBusy(el, true);
    analysis = null;
    updateActions();
    try {
      const result = await api.post("/api/sync/analyze", { item_id: item.id, filename, reference, idempotency_key: randomKey() });
      jobId = result.job.id;
      poll();
    } catch (error) {
      setBusy(el, false);
      setHTML($("[data-sync-area]", root), errorBox(error.message));
    }
  });
  on(root, "click", "[data-sync-cancel]", async (_ev, el) => {
    if (busy(el)) return;
    setBusy(el, true);
    try {
      await api.post(`/api/jobs/${jobId}/cancel`, {});
    } catch (error) {
      toast(error.message, "danger");
    }
  });
  discard.addEventListener("click", async () => {
    if (!analysis) return;
    try {
      analysis = await api.del(`/api/sync/analyses/${analysis.analysis_id}`);
      toast("Result discarded; the synchronized copy was deleted", "success");
      renderResult();
      keepFocus();
    } catch (error) {
      toast(error.message, "danger");
    }
  });
  applyButton.addEventListener("click", async () => {
    if (!analysis || busy(applyButton)) return;
    setBusy(applyButton, true);
    const page = pageToken();
    try {
      const plan = await api.post("/api/plans/sync-apply", { analysis_ids: [analysis.analysis_id] });
      if (!page.stale()) confirmPlan(plan, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
    } finally {
      setBusy(applyButton, false);
    }
    updateActions();
  });

  (async () => {
    try {
      sources = await api.get("/api/sync/sources", { item_id: item.id, filename });
      if (closed) return;
      analysis = sources.previous && sources.previous.status !== "running" ? sources.previous : null;
      renderSources();
      speech.follow();
    } catch (error) {
      if (!closed) setHTML(root, errorBox(error.message));
    }
  })();
  return modal;
}

const TARGET_LANGS = [["pt-BR", "Brazilian Portuguese (PT-BR)"], ["en", "English"], ["pt", "Generic Portuguese"], ["und", "Unlabeled"]];
const VARIANTS = [["standard", "Regular"], ["sdh", "SDH / HI / CC"], ["forced", "Forced"]];

/** Batch analysis for a library selection: one target subtitle per item, read-only. */
export function autoSyncBatchDialog({ library, selection, onStarted }) {
  const modal = openModal({
    title: "Auto Sync analysis",
    subtitle: badge("Local processing · no files changed", "muted"),
    body: html`<form class="stack" data-sync-batch>
      <div class="callout callout-info">${icon("layers")}<div><strong>Scope:</strong> <span data-scope-text>${selection.label}</span>
        <div class="small">The server verifies this scope again when building the plan.</div></div></div>
      <div class="form-grid">
        <div class="field"><label for="sb-lang">Subtitle to synchronize</label><select id="sb-lang" name="language">
          ${TARGET_LANGS.map(([v, l]) => html`<option value="${v}">${l}</option>`)}</select>
          <small>Exactly one matching external SRT per item; other items are listed and skipped.</small></div>
        <div class="field"><label for="sb-variant">Variant</label><select id="sb-variant" name="variant">
          ${VARIANTS.map(([v, l]) => html`<option value="${v}">${l}</option>`)}</select></div>
      </div>
      <fieldset class="field"><legend>Reference</legend><div class="choice-list">
        <label class="choice"><input type="radio" name="method" value="audio" checked><span><span class="choice-title">Video audio</span>
          <span class="small muted">The single dialogue track (or the single default one). Items with several possible tracks are
          reported for an individual choice.</span></span></label>
        <label class="choice"><input type="radio" name="method" value="reference"><span><span class="choice-title">Best reference subtitle</span>
          <span class="small muted">Another correctly timed subtitle of the item: external regular, then external SDH, then
          embedded text tracks. Ties are reported for an individual choice; forced and commentary tracks are never used.</span></span></label>
      </div></fieldset>
      <p class="muted small">The analysis runs one item at a time in a bounded local process. Nothing in the library changes:
        you review every result afterwards and apply only the ones you select, each after a verified backup.</p>
      <div class="form-actions"><button type="button" class="btn btn-ghost" data-close>Cancel</button>
        <button class="btn btn-primary" type="submit">${icon("eye", { size: 16 })} Preview plan</button></div></form>`,
  });
  const form = $("[data-sync-batch]", modal.content);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const body = {
      library, ...selection.body, language: form.language.value, variant: form.variant.value, method: form.method.value,
    };
    modal.close();
    const page = pageToken();
    try {
      const plan = await api.post("/api/plans/sync-analysis", body);
      if (!page.stale()) confirmPlan(plan, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
    }
  });
  return modal;
}

function resultModal(analysis, label, { onStarted } = {}) {
  let speech = null;
  const modal = openModal({
    title: "Auto Sync result",
    subtitle: html`<span class="small">${label}</span>`,
    wide: true,
    body: html`<div data-result-body>${syncResult(analysis)}</div>`,
    onClose: () => speech?.off(),
    footer: html`<button class="btn btn-ghost" data-close type="button">Close</button>
      ${analysis.has_candidate ? html`<a class="btn" href="/api/sync/analyses/${analysis.analysis_id}/download" download>
        ${icon("download", { size: 16 })} Download synchronized copy</a>` : ""}
      ${analysis.applicable ? html`<button class="btn btn-primary" type="button" data-sync-apply-one>${icon("shield", { size: 16 })}
        ${analysis.individual_review ? "Review and apply this one…" : "Apply this one with backup…"}</button>` : ""}`,
  });
  bindLocalized(modal.content, () => analysis);
  // The batch list carries the result only; the detail adds what speech verification needs.
  const body = $("[data-result-body]", modal.content);
  const reload = async () => {
    const fresh = await api.get(`/api/sync/analyses/${analysis.analysis_id}`);
    if (!body.isConnected) return;
    analysis = fresh;
    setHTML(body, syncResult(analysis));
    // The footer follows too: a mismatch (or a verification in progress) withdraws "Apply".
    const applyOne = modal.dialog.querySelector("[data-sync-apply-one]");
    if (applyOne) {
      const usable = analysis.applicable && !analysis.speech?.active_job;
      applyOne.hidden = !usable;
      applyOne.disabled = !usable;
    }
    speech?.follow();
  };
  speech = bindSpeech(body, () => analysis, reload);
  reload().catch(() => {});
  modal.dialog.querySelector("[data-sync-apply-one]")?.addEventListener("click", async (ev) => {
    const el = ev.currentTarget;
    if (el.getAttribute("aria-disabled") === "true") return;
    el.setAttribute("aria-disabled", "true");
    try {
      const plan = await api.post("/api/plans/sync-apply", { analysis_ids: [analysis.analysis_id] });
      modal.close();
      confirmPlan(plan, { onStarted });
    } catch (error) {
      toast(error.message, "danger");
      el.removeAttribute("aria-disabled");
    }
  });
  return modal;
}

/** Review of an analysis job: select results to apply (each needs a plan and confirmation). */
export async function mountSyncReview(container, job, { onStarted } = {}) {
  setHTML(container, loadingState("Loading results…"));
  let data;
  try {
    data = await api.get(`/api/sync/jobs/${job.id}/analyses`);
  } catch (error) {
    setHTML(container, errorBox(error.message));
    return () => {};
  }
  const analyses = data.analyses;
  // Only results eligible for ordinary approval can be selected together (server decision).
  const applicable = analyses.filter((a) => a.applicable && a.batch_eligible !== false);
  const individual = analyses.filter((a) => a.applicable && a.individual_review);
  const counts = {};
  analyses.forEach((a) => {
    counts[a.outcome] = (counts[a.outcome] || 0) + 1;
  });
  setHTML(container, html`<div class="stack" data-sync-review>
    <div class="results-meta">${Object.entries(counts).map(([k, v]) => badge(`${v} ${(OUTCOME[k] || [k])[0].toLowerCase()}`, (OUTCOME[k] || [0, "muted"])[1]))}
      ${data.not_analyzed.length ? badge(`${data.not_analyzed.length} not analyzed`, "muted") : ""}</div>
    ${individual.length ? callout("warning", html`${fmtInt(individual.length)} result(s) need individual review: their localized
      synchronization could not be verified. Open each with <strong>Review</strong> and apply it on its own; they are never part of a
      batch replacement.`) : ""}
    ${analyses.length ? html`<div class="table-wrap"><table class="table compact table-cards" data-sync-results>
      <thead><tr><th class="col-check"><input type="checkbox" data-sync-all aria-label="Select every applicable result"
          ${applicable.length ? "" : "disabled"}></th><th>Subtitle</th><th>Result</th><th>Localized</th><th>Correction</th>
        <th class="col-actions"><span class="visually-hidden">Actions</span></th></tr></thead>
      <tbody>${analyses.map((a) => html`<tr data-analysis="${a.analysis_id}">
        <td class="col-check top"><input type="checkbox" data-sync-pick="${a.analysis_id}" aria-label="Apply ${a.filename}"
          ${applicable.includes(a) ? "" : "disabled"}></td>
        <td class="top wrap sync-subject"><div class="cell-title">${a.filename}</div>
          ${a.location ? html`<div class="cell-sub">${a.location}</div>` : ""}<div class="cell-sub">${a.reference?.label || a.method_label}</div></td>
        <td class="top wrap" data-label="Result">${outcomeBadge(a)}${a.status === "applied" ? badge("Applied", "success") : ""}
          ${a.expired ? badge("Expired", "warning") : ""}
          ${a.outcome !== "candidate" && (a.reasons?.[0] || a.message) ? html`<div class="cell-sub">${a.reasons?.[0] || a.message}</div>` : ""}
          ${sectionAudio(a) && a.offset_ms !== null && a.offset_ms !== undefined
            ? html`<div class="cell-sub">Agreement ${a.agreement ?? "—"} · sections: ${sectionSummary(a)[0].toLowerCase()}</div>`
            : a.evidence?.overlap_after !== undefined ? html`<div class="cell-sub">Overlap ${pct(a.evidence.overlap_before)} → ${pct(a.evidence.overlap_after)}</div>` : ""}</td>
        <td class="top wrap" data-label="Localized" data-sync-localized="${localizedShown(a) ? a.localized.status : "none"}">${localizedShown(a)
          ? localizedBadge(a)
          : html`<span class="muted small">${a.method !== "audio" ? "Not applicable (reference subtitle)"
            : a.offset_ms !== null && a.offset_ms !== undefined ? "Not used: alignment rejected" : "—"}</span>`}
          <div class="cell-sub" data-sync-eligibility>${(() => {
            const [text, tone] = reviewState(a);
            return html`<span class="text-${tone}">${text}</span>`;
          })()}</div>
          ${speechShown(a) && a.speech.result !== "not_evaluated" ? html`<div class="cell-sub" data-sync-speech="${a.speech.result}">Speech:
            ${speechBadge(a)}</div>` : ""}</td>
        <td class="top nowrap ${a.applicable ? "" : "muted"}" data-label="Correction">${a.offset_ms !== null && a.offset_ms !== undefined
          ? html`<div class="${a.applicable ? "strong" : ""} nums">${fmtOffset(a.offset_ms)}</div>
            <div class="cell-sub">${a.scale && Math.abs(a.scale - 1) > 1e-12 ? `speed ${speedText(a)[0]}` : "no speed change"}</div>` : "—"}</td>
        <td class="col-actions top"><div class="track-actions">
          ${a.offset_ms !== null && a.offset_ms !== undefined ? html`<button type="button" class="btn btn-xs" data-sync-view="${a.analysis_id}">${icon("eye", { size: 14 })} Review</button>` : ""}
          ${a.has_candidate ? html`<a class="btn btn-xs btn-ghost" href="/api/sync/analyses/${a.analysis_id}/download" download
            aria-label="Download synchronized copy of ${a.filename}" title="Download synchronized copy">${icon("download", { size: 14 })}</a>` : ""}</div></td>
      </tr>`)}</tbody></table></div>` : emptyState("No analyses", "No subtitle of this job was analyzed.", "", "inbox")}
    ${data.not_analyzed.length ? html`<details class="refine"><summary>${fmtInt(data.not_analyzed.length)} item(s) not analyzed</summary>
      <ul class="small plain-list">${data.not_analyzed.map((s) => html`<li><strong>${s.label}</strong> — ${s.reason || s.status}</li>`)}</ul></details>` : ""}
    <div class="form-actions"><button type="button" class="btn btn-sm btn-ghost" data-sync-select-applicable
        ${applicable.length ? "" : "disabled"}>Select all applicable (${applicable.length})</button>
      <span class="muted small" data-sync-selected>0 selected</span>
      <button type="button" class="btn btn-primary" data-sync-apply-selected disabled>${icon("shield", { size: 16 })} Apply selected with backup…</button></div>
  </div>`);
  const picked = () => [...container.querySelectorAll("[data-sync-pick]:checked")].map((el) => el.dataset.syncPick);
  const refresh = () => {
    const n = picked().length;
    $("[data-sync-selected]", container).textContent = `${n} selected`;
    $("[data-sync-apply-selected]", container).disabled = n === 0;
  };
  const offs = [
    on(container, "change", "[data-sync-pick]", refresh),
    on(container, "change", "[data-sync-all]", (_ev, el) => {
      container.querySelectorAll("[data-sync-pick]:not(:disabled)").forEach((box) => {
        box.checked = el.checked;
      });
      refresh();
    }),
    on(container, "click", "[data-sync-select-applicable]", () => {
      container.querySelectorAll("[data-sync-pick]:not(:disabled), [data-sync-all]:not(:disabled)").forEach((box) => {
        box.checked = true;
      });
      refresh();
    }),
    on(container, "click", "[data-sync-view]", (_ev, el) => {
      const a = analyses.find((x) => x.analysis_id === el.dataset.syncView);
      if (a) resultModal(a, a.label, { onStarted });
    }),
    on(container, "click", "[data-sync-apply-selected]", async (_ev, el) => {
      // aria-disabled keeps focus here, so the confirmation returns to this button.
      if (el.getAttribute("aria-disabled") === "true") return;
      el.setAttribute("aria-disabled", "true");
      const page = pageToken();
      try {
        const plan = await api.post("/api/plans/sync-apply", { analysis_ids: picked() });
        if (!page.stale()) confirmPlan(plan, { onStarted });
      } catch (error) {
        toast(error.message, "danger");
      } finally {
        el.removeAttribute("aria-disabled");
      }
      refresh();
    }),
  ];
  return () => offs.forEach((off) => off());
}
