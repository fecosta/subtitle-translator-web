import { api } from "../api.js";
import {
  badge, bindTabs, callout, errorBox, modelOptions, modelPriceHint, pageHeader, tabList, tabPanel, toast,
} from "../components.js";
import { $, $all, fmtDate, fmtInt, fmtRelative, html, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";
import { THEMES, applyTheme, currentTheme } from "../theme.js";

const TABS = [
  { key: "general", label: "General", icon: "settings" },
  { key: "translation", label: "Translation", icon: "translate" },
  { key: "opensubtitles", label: "OpenSubtitles", icon: "globe" },
  { key: "storage", label: "Libraries & storage", icon: "disk" },
  { key: "system", label: "System", icon: "server" },
];

function check(ok, yes = "Yes", no = "No") {
  return ok ? html`<span class="text-success">${icon("check", { size: 14 })} ${yes}</span>` : html`<span class="text-danger">${icon("x", { size: 14 })} ${no}</span>`;
}

function storageBlock(storage) {
  const status = storage.status;
  return html`<dl class="kv">
      <dt>Status</dt><dd>${badge(status.ok ? "Verified" : status.state, status.ok ? "success" : "danger", "", "badge-dot")}
        <span class="small">${status.message}</span><div class="cell-sub">Checked ${fmtRelative(status.checked_at)} · ${fmtDate(status.checked_at)}</div></dd>
      <dt>Expected mount point</dt><dd><code>${storage.mount_point || "not configured"}</code></dd>
      <dt>Expected filesystem</dt><dd><code>${storage.expected_fstype || "—"}</code> from <code>${storage.expected_source || "—"}</code></dd>
      <dt>Observed</dt><dd>${status.actual_fstype ? html`<code>${status.actual_fstype}</code> from <code>${status.actual_source}</code>` : "—"}</dd>
    </dl>
    <div class="table-wrap"><table class="table compact table-cards"><thead><tr><th>Root</th><th>Path</th><th>Available</th><th>Readable</th><th>Writable</th></tr></thead>
      <tbody>${status.roots.map((r) => html`<tr><td><strong>${r.label}</strong></td><td data-label="Path"><code>${r.path}</code></td>
        <td data-label="Available">${check(r.available, "Available", `Unavailable${r.error ? `: ${r.error}` : ""}`)}</td>
        <td data-label="Readable">${check(r.readable)}</td><td data-label="Writable">${check(r.writable)}</td></tr>`)}</tbody></table></div>
    ${storage.verification_required ? "" : callout("warning", "Storage identity verification is disabled (development mode).")}`;
}

const AUTH = {
  ok: ["Authenticated", "success"],
  failed: ["Authentication failed", "danger"],
  not_used: ["No account (search only)", "muted"],
  not_checked: ["Not checked yet", "muted"],
};

function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${(n / 1024 / 1024).toFixed(1)} MiB`;
}

export function providerBlock(p) {
  const [authLabel, authTone] = AUTH[p.auth] || [p.auth, "muted"];
  const a = p.allowance;
  return html`<dl class="kv">
      <dt>Status</dt><dd>${badge(p.configured ? "Configured" : p.enabled ? "Not configured" : "Disabled", p.configured ? "success" : "warning", "", "badge-dot")}
        ${p.api_key_configured ? "" : html` <span class="muted small">API key missing (<code>secrets/opensubtitles_api_key</code>)</span>`}</dd>
      <dt>Account</dt><dd>${badge(authLabel, authTone)}${p.level ? html` <span class="muted small">${p.level}${p.vip ? " · VIP" : ""}</span>` : ""}</dd>
      <dt>Downloads remaining</dt><dd data-allowance>${a.known ? html`<strong class="nums">${fmtInt(a.remaining)}</strong>${a.allowed !== null ? ` of ${fmtInt(a.allowed)}` : ""}
          ${a.reset_time_utc ? html` <span class="muted small">· resets ${a.reset_time_utc}</span>` : ""}
          <div class="cell-sub">As last reported by the provider ${fmtRelative(a.updated_at)} (${fmtDate(a.updated_at)}); it may be stale.</div>`
        : html`Unknown <div class="cell-sub">${p.account_configured ? "Test the connection to refresh it." : "Reported only when an account is configured."}</div>`}</dd>
      <dt>Last success</dt><dd>${fmtDate(p.last_success_at)}</dd>
      <dt>Last error</dt><dd>${p.last_error ? html`<span class="text-danger">${p.last_error}</span>
        <div class="cell-sub">${p.last_error_kind ? `${p.last_error_kind.replace("_", " ")} · ` : ""}${fmtDate(p.last_error_at)}</div>` : "—"}</dd>
      <dt>Limits</dt><dd>${fmtInt(p.limits.max_batch_items)} items per search job · ${fmtInt(p.limits.max_batch_downloads)} downloads per job ·
        ${fmtInt(p.limits.max_download_kb)} KiB per file · results kept ${p.limits.search_ttl_hours} h</dd>
    </dl>`;
}

function formActions(label) {
  return html`<div class="form-actions span-2"><span class="unsaved" data-unsaved hidden>${icon("alert", { size: 14 })} Unsaved changes</span>
    <button class="btn btn-ghost" type="reset">Discard</button>
    <button class="btn btn-primary" type="submit">${icon("check", { size: 16 })} ${label}</button></div>`;
}

function card(title, iconName, body, extra = "") {
  return html`<section class="card"><header class="card-header"><h2>${icon(iconName, { size: 18 })} ${title}</h2>${extra}</header>
    <div class="card-body">${body}</div></section>`;
}

function generalTab(s) {
  const theme = currentTheme();
  return html`<div class="grid grid-2"><div>
    ${card("Appearance", "sun", html`<div class="field"><span class="field-label" id="theme-label">Theme</span>
      <div class="segmented" role="radiogroup" aria-labelledby="theme-label">
        ${THEMES.map(([v, i, l]) => html`<button type="button" role="radio" data-theme-choice="${v}" aria-checked="${String(theme === v)}">${icon(i, { size: 16 })} ${l}</button>`)}
      </div><small>Stored in this browser only. System follows the operating system setting.</small></div>`)}
    ${card("Library display", "library", html`<form class="form-grid" data-general>
      <div class="field"><label for="s-page">Items per page</label>
        <input id="s-page" name="page_size" type="number" min="10" max="200" value="${s.preferences.page_size}">
        <small>Between 10 and 200. Pagination is server-side.</small></div>
      ${formActions("Save")}</form>`)}
    </div><div>
    ${card("About this page", "info", html`<p class="small">Credentials, authorized media roots and the expected NAS identity are
      server-side configuration and cannot be changed here. Opening Settings never contacts OpenAI or OpenSubtitles.</p>`)}
  </div></div>`;
}

function translationTab(s) {
  const d = s.defaults;
  return html`<div class="grid grid-2"><div>
    ${card("Translation defaults", "translate", html`<form class="form-grid" data-defaults>
      <div class="field"><label for="s-model">Model</label><select id="s-model" name="model" data-model-select>
        ${modelOptions(s.models, d.model)}</select>
        ${modelPriceHint(s.models, d.model)}</div>
      <div class="field"><label for="s-batch">Batch size</label>
        <input id="s-batch" name="batch_size" type="number" min="1" max="${s.max_batch_size}" value="${d.batch_size}">
        <small>Subtitle entries per request (1–${s.max_batch_size}).</small></div>
      <div class="field"><label for="s-from">Default source language</label><select id="s-from" name="source_lang">
        ${s.languages.map((l) => html`<option value="${l.code}" ${l.code === d.source_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
      <div class="field"><label for="s-to">Default target language</label><select id="s-to" name="target_lang">
        ${s.languages.map((l) => html`<option value="${l.code}" ${l.code === d.target_lang ? "selected" : ""}>${l.name} (${l.code})</option>`)}</select></div>
      <div class="field span-2"><label for="s-budget">Default estimated spending ceiling (USD)</label>
        <input id="s-budget" name="budget" type="number" min="0" step="0.01" value="${d.budget_usd ?? ""}" placeholder="No ceiling">
        <small>A local estimate checked before each file and batch; not an OpenAI billing cap. Leave empty for no ceiling.</small></div>
      ${formActions("Save defaults")}</form>`)}
    </div><div>
    ${card("OpenAI", "sparkles", html`<p class="small">The key is read from a server-side secret file and is never sent to the browser.
        ${s.openai.configured ? "" : html` Create <code>secrets/openai_api_key</code> in the deployment folder and restart.`}</p>
      <dl class="kv"><dt>Request timeout</dt><dd>${s.openai.timeout_seconds}s</dd>
        <dt>Retries</dt><dd>CLI retry loop (${s.openai.cli_max_retries} retries with backoff); SDK retries disabled</dd>
        <dt>Pricing</dt><dd>${s.models.filter((m) => m.pricing_known).map((m) => html`<div><code>${m.name}</code> $${m.input_per_million} in / $${m.output_per_million} out per 1M tokens</div>`)}
          <div class="cell-sub">Used only for local estimates.</div></dd></dl>`,
      badge(s.openai.configured ? "API key configured" : "Not configured", s.openai.configured ? "success" : "warning", "", "badge-dot"))}
  </div></div>`;
}

function providerTab(s) {
  return html`<div class="grid grid-2"><div>
    ${card("Connection", "globe", html`<p class="small">Official OpenSubtitles.com REST API. Credentials are server-side secrets and are never sent
        to the browser. The values below are the last ones stored locally; nothing is requested until you test the connection.</p>
      <div data-provider>${providerBlock(s.provider)}</div>`,
      html`<button type="button" class="btn btn-sm" data-provider-test ${s.provider.configured ? "" : "disabled"}
        title="Authenticates (when an account is configured) and refreshes the allowance; never downloads">${icon("refresh", { size: 16 })} Test connection</button>`)}
    </div><div>
    ${card("Search defaults", "search", html`<form class="form-grid cols-1" data-provider-form>
      <div class="field"><label for="s-plang">Default subtitle language</label><select id="s-plang" name="provider_language">
        ${s.provider.languages.map((l) => html`<option value="${l.code}" ${l.code === s.provider.default_language ? "selected" : ""}>${l.name}</option>`)}</select></div>
      ${formActions("Save")}</form>`)}
    ${card("Allowance and privacy", "shield", html`<p class="small">Searching is free. Each download uses one from the account's daily
        allowance and always needs an explicit confirmation of a plan.</p>
      <p class="muted small">Sent to OpenSubtitles: language, media type, title (from the folder name; for a movie file
        without its own folder, the part of the file name before the year or release tags), year, season/episode,
        explicit IMDb/TMDB ids in folder names and, when enabled, the video's moviehash. Paths, release names and the rest of
        file names stay on this server.</p>`)}
  </div></div>`;
}

function storageTab(s) {
  return html`<div class="grid grid-2"><div>
    ${card("Libraries", "library", html`<form data-libraries class="form-grid cols-1">
      ${s.libraries.map((l) => html`<fieldset class="library-pref"><legend>${l.label}</legend>
        <label class="check"><input type="checkbox" name="enabled-${l.key}" ${l.enabled ? "checked" : ""}> <span>Enabled for scans</span></label>
        <div class="field"><label for="sub-${l.key}">Folder within <code>${l.path}</code></label>
          <input id="sub-${l.key}" name="subpath-${l.key}" value="${l.subpath}" placeholder="(entire root)"></div></fieldset>`)}
      <p class="muted small">Only folders inside the server-authorized roots can be selected. Rescan after changing them.</p>
      ${formActions("Save libraries")}</form>`)}
    ${card("Subtitle backups", "archive", html`<dl class="kv"><dt>Backups</dt><dd data-backups-count>${fmtInt(s.backups.count)} (${fmtBytes(s.backups.bytes)})</dd>
        <dt>Location</dt><dd>${s.backups.location}, outside the media folders</dd>
        <dt>Retention</dt><dd>Never deleted automatically</dd></dl>
      <p class="muted small">A verified backup is taken before every timing adjustment or restoration. Restore from the
        item's History tab in the library.</p>`)}
    </div><div>
    ${card("NAS storage", "disk", html`<div data-storage>${storageBlock(s.storage)}</div>`,
      html`<button type="button" class="btn btn-sm" data-verify title="Re-check the mount identity and root access (read-only)">${icon("refresh", { size: 16 })} Verify now</button>`)}
  </div></div>`;
}

function autoSyncCard(sync) {
  if (!sync) return "";
  const engine = sync.engine || {};
  const l = sync.limits;
  return card("Auto Sync", "sparkles", html`<dl class="kv" data-auto-sync-status>
      <dt>Status</dt><dd>${!sync.enabled ? badge("Disabled (ST_SYNC_ENABLED)", "muted")
        : engine.available ? badge("Available", "success", "", "badge-dot") : badge("Unavailable", "danger", "", "badge-dot")}</dd>
      ${sync.enabled ? html`<dt>Engine</dt><dd>FFsubsync ${engine.engine_version || "?"} · WebRTC VAD ${engine.webrtcvad || "?"} · numpy ${engine.numpy || "?"}</dd>
        ${engine.error ? html`<dt>Error</dt><dd class="text-danger">${engine.error}</dd>` : ""}` : ""}
      <dt>Limits</dt><dd>offset ±${l.max_offset_seconds} s · media up to ${l.max_media_hours} h · ${l.timeout_seconds / 60} min timeout ·
        ${l.memory_mb} MB memory · ${l.max_batch_items} items per batch</dd>
      <dt>Results</dt><dd>${fmtInt(sync.results.stored_results)} stored (${fmtBytes(sync.results.bytes)}) · kept ${l.result_ttl_hours} h</dd></dl>
    <p class="muted small">Analysis runs locally in a separate, bounded process. No OpenAI requests and no OpenSubtitles allowance are used.</p>`);
}

function systemTab(s) {
  return html`<div class="grid grid-2"><div>
    ${card("Security", "shield", html`<dl class="kv">
      <dt>Administrator</dt><dd>${s.security.username}</dd>
      <dt>Session idle timeout</dt><dd>${s.security.session_idle_hours} h</dd>
      <dt>Secure cookies</dt><dd>${s.security.cookie_secure ? "Yes (HTTPS)" : "No (plain HTTP on the trusted LAN/tailnet)"}</dd>
      <dt>Allowed hosts</dt><dd>${s.security.allowed_hosts.map((h) => html`<code class="tag">${h}</code>`)}</dd>
      <dt>Max upload</dt><dd>${s.limits.max_upload_mb} MB</dd></dl>`)}
    </div><div>
    ${card("About", "info", html`<dl class="kv">
      <dt>Version</dt><dd>${s.about.version}</dd>
      <dt>CLI engine</dt><dd><code>${(s.about.cli_installed_commit || "unknown").slice(0, 12)}</code>
        ${s.about.cli_installed_commit === s.about.cli_reference_commit ? badge("Matches reference", "success") : badge("Differs from reference", "warning")}</dd>
      <dt>ffmpeg</dt><dd>${check(s.about.ffmpeg, "Found", "Missing")}</dd>
      <dt>ffprobe</dt><dd>${check(s.about.ffprobe, "Found", "Missing")}</dd></dl>`)}
    ${autoSyncCard(s.auto_sync)}
  </div></div>`;
}

function render(s, tab) {
  return html`${pageHeader({
      title: "Settings",
      description: "Defaults and preferences. Secrets, authorized roots and the NAS identity are server-side and read-only here.",
    })}
    <div class="tabs-row">${tabList({ id: "settings", label: "Settings sections", active: tab, attr: "data-settings-tab", tabs: TABS })}</div>
    ${tabPanel("settings", "general", tab, generalTab(s))}
    ${tabPanel("settings", "translation", tab, translationTab(s))}
    ${tabPanel("settings", "opensubtitles", tab, providerTab(s))}
    ${tabPanel("settings", "storage", tab, storageTab(s))}
    ${tabPanel("settings", "system", tab, systemTab(s))}`;
}

export async function settingsView(root, params, ctx) {
  let settings = await ctx.settings(true);
  const tab = TABS.some((t) => t.key === params.get("tab")) ? params.get("tab") : "general";
  const crumb = (key) => ctx.setCrumbs([{ label: "Settings", href: "#/settings" }, { label: TABS.find((t) => t.key === key).label }]);
  crumb(tab);
  setHTML(root, render(settings, tab));
  const dirty = new Set();

  // Unsaved-changes indication per form, mirrored as a dot on the form's tab.
  const markDirty = (form, value) => {
    const key = [...form.attributes].find((a) => a.name.startsWith("data-"))?.name || "form";
    if (value) dirty.add(key);
    else dirty.delete(key);
    const flag = form.querySelector("[data-unsaved]");
    if (flag) flag.hidden = !value;
    const panel = form.closest("[role=tabpanel]");
    const tabButton = panel && document.getElementById(panel.getAttribute("aria-labelledby"));
    if (tabButton) {
      const pending = $all("[data-unsaved]", panel).some((el) => !el.hidden);
      tabButton.classList.toggle("has-unsaved", pending);
      if (pending) tabButton.setAttribute("aria-description", "Unsaved changes");
      else tabButton.removeAttribute("aria-description");
    }
  };
  const onBeforeUnload = (ev) => {
    if (dirty.size) {
      ev.preventDefault();
      ev.returnValue = "";
    }
  };
  window.addEventListener("beforeunload", onBeforeUnload);

  // After a save, "Discard" must return to the saved values, not the ones from page load.
  const commitDefaults = (form) => {
    for (const el of form.elements) {
      if (el instanceof HTMLSelectElement) for (const opt of el.options) opt.defaultSelected = opt.selected;
      else if (el instanceof HTMLInputElement && (el.type === "checkbox" || el.type === "radio")) el.defaultChecked = el.checked;
      else if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement) el.defaultValue = el.value;
    }
  };

  const save = async (form, body, message) => {
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      settings = await api.put("/api/settings", body);
      ctx.invalidateSettings();
      commitDefaults(form);
      markDirty(form, false);
      toast(message, "success");
    } catch (error) {
      toast(error.message, "danger");
    } finally {
      button.disabled = false;
    }
  };

  const offs = [
    () => window.removeEventListener("beforeunload", onBeforeUnload),
    bindTabs(root, (key) => {
      history.replaceState(null, "", `#/settings?tab=${key}`);
      crumb(key);
    }),
    on(root, "input", "form", (_ev, form) => markDirty(form, true)),
    on(root, "change", "form", (_ev, form) => markDirty(form, true)),
    on(root, "reset", "form", (_ev, form) => setTimeout(() => markDirty(form, false), 0)),
    on(root, "submit", "[data-general]", (ev, form) => {
      ev.preventDefault();
      save(form, { page_size: Number(form.page_size.value) }, "Library display saved");
    }),
    on(root, "submit", "[data-defaults]", (ev, form) => {
      ev.preventDefault();
      save(form, {
        model: form.model.value,
        batch_size: Number(form.batch_size.value),
        source_lang: form.source_lang.value,
        target_lang: form.target_lang.value,
        budget_usd: form.budget.value ? Number(form.budget.value) : null,
        clear_budget: !form.budget.value,
      }, "Translation defaults saved");
    }),
    on(root, "submit", "[data-libraries]", (ev, form) => {
      ev.preventDefault();
      const libraries = {};
      for (const l of settings.libraries) {
        libraries[l.key] = { enabled: form[`enabled-${l.key}`].checked, subpath: form[`subpath-${l.key}`].value };
      }
      save(form, { libraries }, "Libraries saved. Rescan to refresh the inventory.");
    }),
    on(root, "submit", "[data-provider-form]", (ev, form) => {
      ev.preventDefault();
      save(form, { provider_language: form.provider_language.value }, "Default subtitle language saved");
    }),
    on(root, "click", "[data-verify]", async (_ev, el) => {
      el.disabled = true;
      try {
        const status = await api.post("/api/storage/verify");
        setHTML($("[data-storage]", root), storageBlock({ ...settings.storage, status }));
        toast(status.ok ? "Storage verified" : `Storage unavailable: ${status.message}`, status.ok ? "success" : "danger");
      } catch (error) {
        setHTML($("[data-storage]", root), errorBox(error.message));
      } finally {
        el.disabled = false;
      }
    }),
    on(root, "click", "[data-provider-test]", async (_ev, el) => {
      el.disabled = true;
      try {
        const result = await api.post("/api/provider/test");
        setHTML($("[data-provider]", root), providerBlock(result));
        toast(result.message, "success");
      } catch (error) {
        toast(error.message, "danger");
        try {
          setHTML($("[data-provider]", root), providerBlock(await api.get("/api/provider/status")));
        } catch {
          // keep the previous status
        }
      } finally {
        el.disabled = false;
      }
    }),
    on(root, "click", "[data-theme-choice]", (_ev, el) => {
      applyTheme(el.dataset.themeChoice);
      for (const b of $all("[data-theme-choice]", root)) b.setAttribute("aria-checked", String(b === el));
    }),
  ];
  return () => offs.forEach((off) => off());
}
