import { api } from "./api.js";
import { $, fmtDate, fmtInt, fmtRelative, fmtUSD, html, on, percent, randomKey, setHTML } from "./dom.js";
import { icon } from "./icons.js";

export const CATEGORY = {
  HAS_PT_BR: { label: "PT-BR", tone: "success", hint: "Confirmed Brazilian Portuguese subtitle" },
  HAS_GENERIC_PT: { label: "Generic PT", tone: "teal", hint: "Portuguese subtitle without a Brazil tag" },
  HAS_EN_ONLY: { label: "English only", tone: "info", hint: "English subtitle, no Portuguese" },
  HAS_UNLABELED: { label: "Unlabeled", tone: "violet", hint: "Subtitle without a language tag" },
  HAS_SPECIALIZED_ONLY: { label: "Specialized only", tone: "warning", hint: "Only forced/SDH/HI/CC variants" },
  NO_EXTERNAL_SUBS: { label: "No external subs", tone: "muted", hint: "No external SRT associated" },
  AMBIGUOUS: { label: "Ambiguous", tone: "danger", hint: "Subtitles match more than one video" },
};
export const CATEGORY_ORDER = Object.keys(CATEGORY);

export const JOB_STATUS = {
  pending: { label: "Pending", tone: "muted" },
  running: { label: "Running", tone: "info" },
  paused: { label: "Paused", tone: "warning" },
  completed: { label: "Completed", tone: "success" },
  partially_completed: { label: "Partially completed", tone: "warning" },
  failed: { label: "Failed", tone: "danger" },
  cancelled: { label: "Cancelled", tone: "muted" },
  interrupted: { label: "Interrupted", tone: "orange" },
};

export const ITEM_STATUS = {
  pending: "muted", running: "info", done: "success", skipped: "muted", failed: "danger",
  budget_exceeded: "warning", cancelled: "muted", interrupted: "orange",
};

export const JOB_TYPE = {
  library_scan: "Library scan",
  coverage_scan: "Coverage discovery",
  extract: "Extraction",
  translate: "Translation",
  batch_translate: "Batch translation",
};

export function badge(text, tone = "muted", title = "") {
  return html`<span class="badge badge-${tone}" title="${title}">${text}</span>`;
}

function modelPrice(model) {
  if (!model) return "";
  return model.pricing_known
    ? `$${model.input_per_million} in / $${model.output_per_million} out per 1M tokens`
    : "No local pricing for this model: cost cannot be estimated.";
}

export function modelOptions(models, selected) {
  return models.map((m) => html`<option value="${m.name}" data-price="${modelPrice(m)}"
    ${m.name === selected ? "selected" : ""}>${m.name}${m.pricing_known ? "" : " (pricing unknown)"}</option>`);
}

export function modelPriceHint(models, selected) {
  return html`<small class="muted" data-model-price>${modelPrice(models.find((m) => m.name === selected))}</small>`;
}

// One delegated listener keeps every model select's price hint in sync.
document.addEventListener("change", (ev) => {
  const select = ev.target;
  if (!(select instanceof HTMLSelectElement) || !select.hasAttribute("data-model-select")) return;
  const hint = select.parentElement.querySelector("[data-model-price]");
  if (hint) hint.textContent = select.selectedOptions[0]?.dataset.price || "";
});

export function categoryBadge(category) {
  const meta = CATEGORY[category] || { label: category, tone: "muted", hint: "" };
  return badge(meta.label, meta.tone, meta.hint);
}

export function statusBadge(status) {
  const meta = JOB_STATUS[status] || { label: status, tone: "muted" };
  return badge(meta.label, meta.tone);
}

export function decisionBadge(status) {
  const tones = {
    TRANSLATE: "success", SKIP: "muted", AMBIGUOUS: "danger", ERROR: "danger",
    ELIGIBLE: "success", UNKNOWN: "muted", would_extract: "success", skipped: "muted",
  };
  const labels = {
    TRANSLATE: "Translate", SKIP: "Skip", AMBIGUOUS: "Ambiguous", ERROR: "Error",
    would_extract: "Would extract", skipped: "Skip", ELIGIBLE: "Eligible", UNKNOWN: "Not probed",
  };
  return badge(labels[status] || status, tones[status] || "muted");
}

export function progressBar(done, total, { label = "", indeterminate = false } = {}) {
  const pct = percent(done, total);
  return html`<div class="progress ${indeterminate ? "indeterminate" : ""}" role="progressbar"
      aria-valuemin="0" aria-valuemax="100" aria-valuenow="${indeterminate ? "" : pct}"
      aria-label="${label || "Progress"}">
      <div class="progress-bar" data-pct="${indeterminate ? 35 : pct}"></div>
    </div>`;
}

export function coverageBar(categories, total) {
  if (!total) return html`<div class="coverage-bar empty"><span>No items indexed</span></div>`;
  return html`<div class="coverage-bar" role="img" aria-label="Coverage distribution">
    ${CATEGORY_ORDER.filter((c) => categories[c]).map((c) => html`<span
      class="seg tone-${CATEGORY[c].tone}" data-w="${((categories[c] / total) * 100).toFixed(2)}"
      title="${CATEGORY[c].label}: ${categories[c]}"></span>`)}
  </div>`;
}

export function coverageLegend(categories) {
  return html`<ul class="legend">${CATEGORY_ORDER.map((c) => html`<li>
      <span class="dot tone-${CATEGORY[c].tone}"></span>${CATEGORY[c].label}
      <strong>${fmtInt(categories[c] || 0)}</strong></li>`)}</ul>`;
}

export function freshnessBadge(library) {
  const scan = library.last_successful_scan;
  const map = {
    current: ["Current", "success"], stale: ["Stale", "warning"], partial: ["Partial", "warning"],
    unavailable: ["Never scanned", "muted"], refreshing: ["Refreshing", "info"],
  };
  const [label, tone] = map[library.freshness] || [library.freshness, "muted"];
  const when = scan ? `Last successful scan ${fmtDate(scan.finished_at)}` : "No successful scan yet";
  return html`${badge(label, tone, when)} <span class="muted small" title="${when}">${scan ? fmtRelative(scan.finished_at) : ""}</span>`;
}

export function emptyState(title, body, action = "") {
  return html`<div class="empty-state">${icon("info", { size: 28 })}<h3>${title}</h3><p>${body}</p>${action}</div>`;
}

export function errorBox(message) {
  return html`<div class="callout callout-danger" role="alert">${icon("alert")}<div>${message}</div></div>`;
}

export function callout(tone, content) {
  const ic = tone === "danger" || tone === "warning" ? "alert" : "info";
  return html`<div class="callout callout-${tone}">${icon(ic)}<div>${content}</div></div>`;
}

// ---------------------------------------------------------------- toasts

export function toast(message, tone = "info") {
  const region = $("#toasts");
  const node = document.createElement("div");
  node.className = `toast toast-${tone}`;
  node.setAttribute("role", tone === "danger" ? "alert" : "status");
  setHTML(node, html`${icon(tone === "danger" ? "alert" : tone === "success" ? "check" : "info")}<span>${message}</span>`);
  region.appendChild(node);
  setTimeout(() => node.classList.add("leaving"), 4500);
  setTimeout(() => node.remove(), 5000);
}

// ---------------------------------------------------------------- modal

export function openModal({ title, body, wide = false, onClose }) {
  const dialog = document.createElement("dialog");
  dialog.className = `modal ${wide ? "modal-wide" : ""}`;
  dialog.setAttribute("aria-labelledby", "modal-title");
  setHTML(dialog, html`<header class="modal-header"><h2 id="modal-title">${title}</h2>
      <button class="btn btn-ghost btn-icon" data-close aria-label="Close">${icon("x")}</button></header>
      <div class="modal-body"></div>`);
  const content = dialog.querySelector(".modal-body");
  if (body) setHTML(content, body);
  document.body.appendChild(dialog);
  const close = () => {
    if (dialog.open) dialog.close();
  };
  dialog.addEventListener("close", () => {
    dialog.remove();
    if (onClose) onClose();
  });
  dialog.addEventListener("click", (ev) => {
    if (ev.target === dialog || ev.target.closest("[data-close]")) close();
  });
  dialog.showModal();
  return { dialog, content, close };
}

// ---------------------------------------------------------------- plans

function planEntriesTable(plan) {
  const isExtract = plan.kind === "extract";
  const rows = plan.entries.slice(0, 500);
  return html`<div class="table-wrap plan-table"><table class="table compact">
    <thead><tr><th>Status</th><th>${isExtract ? "Video" : "Item"}</th><th>Details</th>
      ${isExtract ? html`<th>Track</th>` : html`<th class="num">Entries</th><th class="num">Est. cost</th>`}</tr></thead>
    <tbody>${rows.map((e) => html`<tr>
      <td>${decisionBadge(e.status)}</td>
      <td class="wrap">${e.label}</td>
      <td class="wrap small">${e.reason || (e.output_name ? html`→ <code>${e.output_name}</code>` : "")}
        ${e.reason && e.output_name ? html`<div class="muted">→ <code>${e.output_name}</code></div>` : ""}</td>
      ${isExtract
        ? html`<td class="small">${e.track ? `#${e.track.stream_index} · ${e.track.codec}${e.track.title ? ` · ${e.track.title}` : ""}` : "—"}</td>`
        : html`<td class="num">${e.entries ? fmtInt(e.entries) : "—"}</td><td class="num">${e.status === "TRANSLATE" ? fmtUSD(e.est_cost_usd) : "—"}</td>`}
    </tr>`)}</tbody></table>
    ${plan.entries.length > rows.length ? html`<p class="muted small">Showing first ${rows.length} of ${plan.entries.length} entries.</p>` : ""}
  </div>`;
}

export function planSummary(plan) {
  const t = plan.totals;
  const blockers = plan.blockers || [];
  const warnings = plan.warnings || [];
  const stats = plan.kind === "extract"
    ? html`<div class="stat-row">
        <div class="stat"><span>Would extract</span><strong>${fmtInt(t.would_extract)}</strong></div>
        <div class="stat"><span>Skipped</span><strong>${fmtInt(t.skipped)}</strong></div></div>`
    : html`<div class="stat-row">
        <div class="stat"><span>Eligible</span><strong>${fmtInt(t.eligible)}</strong></div>
        <div class="stat"><span>Skipped</span><strong>${fmtInt(t.skipped)}</strong></div>
        <div class="stat"><span>Ambiguous</span><strong>${fmtInt(t.ambiguous)}</strong></div>
        <div class="stat"><span>Errors</span><strong>${fmtInt(t.errors)}</strong></div>
        <div class="stat"><span>Subtitle entries</span><strong>${fmtInt(t.entries)}</strong></div>
        <div class="stat"><span>Batches</span><strong>${fmtInt(t.batches)}</strong></div>
        <div class="stat"><span>Est. input tokens</span><strong>${fmtInt(t.est_input_tokens)}</strong></div>
        <div class="stat"><span>Est. output tokens</span><strong>${fmtInt(t.est_output_tokens)}</strong></div>
        <div class="stat stat-accent"><span>Estimated cost</span><strong>${fmtUSD(t.est_cost_usd)}</strong></div>
        <div class="stat"><span>Ceiling</span><strong>${plan.budget_usd ? fmtUSD(plan.budget_usd) : "none"}</strong></div>
      </div>`;
  return html`${stats}
    ${plan.settings ? html`<p class="muted small">Model <code>${plan.settings.model}</code> ·
      ${plan.settings.source_lang} → ${plan.settings.target_lang} · batch size ${plan.settings.batch_size}
      ${plan.pricing ? html` · $${plan.pricing.input}/$${plan.pricing.output} per 1M tokens (in/out)` : " · pricing unknown"}</p>` : ""}
    ${blockers.map((b) => callout("danger", b))}
    ${warnings.map((w) => callout("warning", w))}
    ${planEntriesTable(plan)}
    <p class="muted small">Plan #${plan.id} · created ${fmtDate(plan.created_at)} · expires ${fmtDate(plan.expires_at)}.
      Plans are read-only previews; nothing has been changed yet.</p>`;
}

/**
 * Show a plan and, if executable, require explicit confirmation before creating the job.
 * The idempotency key is generated once per dialog, so double clicks, retries and
 * reconnects can never create a second job for the same confirmation.
 */
export function confirmPlan(plan, { onStarted } = {}) {
  const paid = plan.kind !== "extract";
  const idempotencyKey = randomKey();
  const cost = plan.totals?.est_cost_usd;
  const modal = openModal({
    title: plan.kind === "extract" ? "Extraction plan" : "Translation plan",
    wide: true,
    body: html`${planSummary(plan)}
      ${plan.executable ? html`<form class="confirm-form" data-confirm>
        ${paid ? html`<label class="check">
          <input type="checkbox" name="ack" required>
          <span>I authorize OpenAI API calls for this plan. Estimated cost <strong>${fmtUSD(cost)}</strong>
          ${plan.budget_usd ? html`, stopping before the local estimated ceiling of <strong>${fmtUSD(plan.budget_usd)}</strong>` : ""}.
          Estimates are not OpenAI billing.</span></label>`
        : html`<label class="check"><input type="checkbox" name="ack" required>
          <span>Write ${fmtInt(plan.totals.would_extract)} new <code>.en.srt</code> file(s) next to the videos.
          Videos and existing subtitles are never modified.</span></label>`}
        <div class="form-actions">
          <button type="button" class="btn btn-ghost" data-close>Cancel</button>
          <button type="submit" class="btn btn-primary">${icon("play")} Confirm and start</button>
        </div></form>` : html`<div class="form-actions"><button class="btn" data-close>Close</button></div>`}`,
  });
  const form = modal.content.querySelector("[data-confirm]");
  if (form) {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const button = form.querySelector("button[type=submit]");
      button.disabled = true;
      button.textContent = "Starting…";
      try {
        const result = await api.post("/api/jobs", {
          plan_id: plan.id, plan_hash: plan.plan_hash, confirm: true, idempotency_key: idempotencyKey,
        });
        modal.close();
        toast(result.created ? `Job #${result.job.id} started` : `Job #${result.job.id} was already started`, "success");
        if (onStarted) onStarted(result.job);
      } catch (error) {
        button.disabled = false;
        button.textContent = "Confirm and start";
        const box = document.createElement("div");
        setHTML(box, errorBox(error.message));
        form.prepend(box);
      }
    });
  }
  return modal;
}

export function bindCloseOnEscape(root, handler) {
  return on(root, "keydown", "*", (ev) => {
    if (ev.key === "Escape") handler();
  });
}
