import { api } from "../api.js";
import { badge, callout, errorBox, modelOptions, modelPriceHint, toast } from "../components.js";
import { $, fmtDate, html, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { applyTheme, currentTheme } from "../theme.js";

function storageBlock(storage) {
  const status = storage.status;
  return html`<dl class="kv">
      <dt>Expected mount point</dt><dd><code>${storage.mount_point || "not configured"}</code></dd>
      <dt>Expected filesystem</dt><dd><code>${storage.expected_fstype || "—"}</code> from <code>${storage.expected_source || "—"}</code></dd>
      <dt>Observed</dt><dd>${status.actual_fstype ? html`<code>${status.actual_fstype}</code> from <code>${status.actual_source}</code>` : "—"}</dd>
      <dt>Status</dt><dd>${badge(status.ok ? "verified" : status.state, status.ok ? "success" : "danger")}
        <span class="small">${status.message}</span><div class="muted small">Checked ${fmtDate(status.checked_at)}</div></dd>
    </dl>
    <div class="table-wrap"><table class="table compact"><thead><tr><th>Root</th><th>Path</th><th>Available</th><th>Readable</th><th>Writable</th></tr></thead>
      <tbody>${status.roots.map((r) => html`<tr><td>${r.label}</td><td><code>${r.path}</code></td>
        <td>${r.available ? "✓" : html`<span class="text-danger">✗ ${r.error || ""}</span>`}</td>
        <td>${r.readable ? "✓" : "✗"}</td><td>${r.writable ? "✓" : "✗"}</td></tr>`)}</tbody></table></div>
    ${storage.verification_required ? "" : callout("warning", "Storage identity verification is disabled (development mode).")}`;
}

function render(s) {
  const d = s.defaults;
  return html`<div class="page-header"><div><h1>Settings</h1>
      <p class="muted">Credentials, authorized roots and the expected NAS identity are server-side configuration and cannot be changed here.</p></div></div>
    <div class="grid grid-2">
      <section class="card"><header class="card-header"><h2>Translation defaults</h2></header>
        <form class="form-grid" data-defaults>
          <div class="field"><label for="s-model">Model</label><select id="s-model" name="model" data-model-select>
            ${modelOptions(s.models, d.model)}</select>
            ${modelPriceHint(s.models, d.model)}</div>
          <div class="field"><label for="s-batch">Batch size</label>
            <input id="s-batch" name="batch_size" type="number" min="1" max="${s.max_batch_size}" value="${d.batch_size}"></div>
          <div class="field"><label for="s-from">Default source language</label><select id="s-from" name="source_lang">
            ${s.languages.map((l) => html`<option value="${l.code}" ${l.code === d.source_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
          <div class="field"><label for="s-to">Default target language</label><select id="s-to" name="target_lang">
            ${s.languages.map((l) => html`<option value="${l.code}" ${l.code === d.target_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
          <div class="field"><label for="s-budget">Default estimated spending ceiling (USD)</label>
            <input id="s-budget" name="budget" type="number" min="0" step="0.01" value="${d.budget_usd ?? ""}" placeholder="No ceiling"></div>
          <div class="field"><label for="s-page">Library page size</label>
            <input id="s-page" name="page_size" type="number" min="10" max="200" value="${s.preferences.page_size}"></div>
          <div class="form-actions span-2"><button class="btn btn-primary" type="submit">Save defaults</button></div>
        </form></section>

      <section class="card"><header class="card-header"><h2>OpenAI</h2>
          ${badge(s.openai.configured ? "API key configured" : "Not configured", s.openai.configured ? "success" : "warning")}</header>
        <p class="small">The key is read from a server-side secret file and is never sent to the browser.
          ${s.openai.configured ? "" : html` Create <code>secrets/openai_api_key</code> in the deployment folder and restart.`}</p>
        <dl class="kv small"><dt>Request timeout</dt><dd>${s.openai.timeout_seconds}s</dd>
          <dt>Retries</dt><dd>CLI retry loop (${s.openai.cli_max_retries} retries with backoff); SDK retries disabled</dd>
          <dt>Pricing</dt><dd>${s.models.filter((m) => m.pricing_known).map((m) => html`<div><code>${m.name}</code> $${m.input_per_million} in / $${m.output_per_million} out per 1M tokens</div>`)}</dd></dl>
      </section>

      <section class="card"><header class="card-header"><h2>Libraries</h2></header>
        <form data-libraries>
          ${s.libraries.map((l) => html`<fieldset class="library-pref"><legend>${l.label}</legend>
            <label class="check"><input type="checkbox" name="enabled-${l.key}" ${l.enabled ? "checked" : ""}> <span>Enabled for scans</span></label>
            <div class="field"><label for="sub-${l.key}">Folder within <code>${l.path}</code></label>
              <input id="sub-${l.key}" name="subpath-${l.key}" value="${l.subpath}" placeholder="(entire root)"></div></fieldset>`)}
          <p class="muted small">Only folders inside the server-authorized roots can be selected.</p>
          <div class="form-actions"><button class="btn btn-primary" type="submit">Save libraries</button></div>
        </form></section>

      <section class="card"><header class="card-header"><h2>NAS storage</h2>
          <button class="btn btn-sm" data-verify>${icon("refresh")} Verify now</button></header>
        <div data-storage>${storageBlock(s.storage)}</div></section>

      <section class="card"><header class="card-header"><h2>Appearance</h2></header>
        <div class="segmented" role="radiogroup" aria-label="Theme">
          ${[["system", "monitor", "System"], ["light", "sun", "Light"], ["dark", "moon", "Dark"]].map(([v, i, l]) => html`<button
            role="radio" data-theme-choice="${v}" aria-checked="${String(currentTheme() === v)}">${icon(i)} ${l}</button>`)}
        </div><p class="muted small">Stored in this browser only.</p></section>

      <section class="card"><header class="card-header"><h2>Security &amp; about</h2></header>
        <dl class="kv small">
          <dt>Administrator</dt><dd>${s.security.username}</dd>
          <dt>Session idle timeout</dt><dd>${s.security.session_idle_hours} h</dd>
          <dt>Secure cookies</dt><dd>${s.security.cookie_secure ? "yes (HTTPS)" : "no (plain HTTP on the trusted LAN/tailnet)"}</dd>
          <dt>Allowed hosts</dt><dd>${s.security.allowed_hosts.map((h) => html`<code class="tag">${h}</code>`)}</dd>
          <dt>Max upload</dt><dd>${s.limits.max_upload_mb} MB</dd>
          <dt>Version</dt><dd>${s.about.version}</dd>
          <dt>CLI engine</dt><dd><code>${(s.about.cli_installed_commit || "unknown").slice(0, 12)}</code>
            ${s.about.cli_installed_commit === s.about.cli_reference_commit ? badge("matches reference", "success") : badge("differs from reference", "warning")}</dd>
          <dt>ffmpeg / ffprobe</dt><dd>${s.about.ffmpeg ? "✓" : "✗"} / ${s.about.ffprobe ? "✓" : "✗"}</dd>
        </dl></section>
    </div>`;
}

export async function settingsView(root, _params, ctx) {
  let settings = await ctx.settings(true);
  setHTML(root, render(settings));
  const offs = [
    on(root, "submit", "[data-defaults]", async (ev, form) => {
      ev.preventDefault();
      try {
        settings = await api.put("/api/settings", {
          model: form.model.value,
          batch_size: Number(form.batch_size.value),
          source_lang: form.source_lang.value,
          target_lang: form.target_lang.value,
          budget_usd: form.budget.value ? Number(form.budget.value) : null,
          clear_budget: !form.budget.value,
          page_size: Number(form.page_size.value),
        });
        ctx.invalidateSettings();
        toast("Defaults saved", "success");
      } catch (error) {
        toast(error.message, "danger");
      }
    }),
    on(root, "submit", "[data-libraries]", async (ev, form) => {
      ev.preventDefault();
      const libraries = {};
      for (const l of settings.libraries) {
        libraries[l.key] = { enabled: form[`enabled-${l.key}`].checked, subpath: form[`subpath-${l.key}`].value };
      }
      try {
        settings = await api.put("/api/settings", { libraries });
        ctx.invalidateSettings();
        toast("Libraries saved. Rescan to refresh the inventory.", "success");
      } catch (error) {
        toast(error.message, "danger");
      }
    }),
    on(root, "click", "[data-verify]", async () => {
      try {
        const status = await api.post("/api/storage/verify");
        setHTML($("[data-storage]", root), storageBlock({ ...settings.storage, status }));
        toast(status.ok ? "Storage verified" : `Storage unavailable: ${status.message}`, status.ok ? "success" : "danger");
      } catch (error) {
        setHTML($("[data-storage]", root), errorBox(error.message));
      }
    }),
    on(root, "click", "[data-theme-choice]", (_ev, el) => {
      applyTheme(el.dataset.themeChoice);
      for (const b of root.querySelectorAll("[data-theme-choice]")) b.setAttribute("aria-checked", b === el);
    }),
  ];
  return () => offs.forEach((off) => off());
}
