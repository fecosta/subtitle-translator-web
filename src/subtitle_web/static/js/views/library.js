import { api } from "../api.js";
import {
  CATEGORY, CATEGORY_ORDER, badge, callout, categoryBadge, confirmPlan, decisionBadge, emptyState,
  errorBox, freshnessBadge, modelOptions, modelPriceHint, openModal, toast,
} from "../components.js";
import { $, $all, debounce, fmtDate, fmtInt, html, navigate, on, setHTML } from "../dom.js";
import { icon } from "../icons.js";

const QUICK_FILTERS = [
  ["missing", "Missing PT-BR"],
  ["translatable", "Ready to translate"],
  ["extractable", "Extractable embedded"],
  ["ambiguous", "Ambiguous"],
  ["probe_error", "Probe errors"],
];

function stateFromParams(params, libraries, settings) {
  const lib = params.get("lib") || libraries[0]?.key;
  return {
    lib,
    q: params.get("q") || "",
    categories: params.getAll("cat"),
    missing: params.get("missing") === "1",
    translatable: params.get("translatable") === "1",
    extractable: params.get("extractable") === "1",
    ambiguous: params.get("ambiguous") === "1",
    probe_error: params.get("probe_error") === "1",
    show: params.get("show") || "",
    sort: params.get("sort") || (libraries.find((l) => l.key === lib)?.kind === "tv" ? "episode" : "title"),
    order: params.get("order") || "asc",
    page: Number(params.get("page") || 1),
    page_size: settings?.preferences?.page_size || 50,
    selected: new Set(),
    allMatching: false,
  };
}

function apiFilters(state) {
  return {
    library: state.lib,
    q: state.q,
    category: state.categories,
    missing_ptbr: state.missing,
    translatable: state.translatable,
    extractable: state.extractable,
    ambiguous: state.ambiguous,
    probe_error: state.probe_error,
    show: state.show || undefined,
  };
}

function filterBody(state) {
  return {
    q: state.q || null,
    categories: state.categories.length ? state.categories : null,
    missing_ptbr: state.missing,
    translatable: state.translatable,
    extractable: state.extractable,
    ambiguous: state.ambiguous,
    probe_error: state.probe_error,
    show: state.show || null,
  };
}

function syncUrl(state) {
  const q = new URLSearchParams();
  q.set("lib", state.lib);
  if (state.q) q.set("q", state.q);
  state.categories.forEach((c) => q.append("cat", c));
  for (const [key] of QUICK_FILTERS) if (state[key]) q.set(key, "1");
  if (state.show) q.set("show", state.show);
  q.set("sort", state.sort);
  if (state.order !== "asc") q.set("order", state.order);
  if (state.page > 1) q.set("page", state.page);
  history.replaceState(null, "", `#/library?${q}`);
}

function itemName(item) {
  if (item.kind === "episode") {
    return html`<div class="cell-title">${item.episode_code ? html`<span class="ep">${item.episode_code}</span>` : ""}
      ${item.display_name}</div><div class="muted small">${item.show_name}${item.season !== null ? ` · Season ${item.season}` : ""}</div>`;
  }
  return html`<div class="cell-title">${item.title}</div>
    <div class="muted small truncate" title="${item.rel_path}">${item.display_name}</div>`;
}

function rows(items, state) {
  return items.map((item) => html`<tr data-id="${item.id}" class="${state.selected.has(item.id) ? "selected" : ""}">
    <td class="col-check"><input type="checkbox" data-select="${item.id}" aria-label="Select ${item.display_name}"
      ${state.selected.has(item.id) || state.allMatching ? "checked" : ""} ${state.allMatching ? "disabled" : ""}></td>
    <td><button class="link-button" data-open="${item.id}">${itemName(item)}</button></td>
    <td data-label="Coverage">${categoryBadge(item.category)}</td>
    <td class="small" data-label="External">${item.external_tags.length ? item.external_tags.map((t) => html`<code class="tag">${t}</code>`) : html`<span class="muted">—</span>`}</td>
    <td class="small" data-label="Embedded">${item.embedded_count === null ? html`<span class="muted" title="Run coverage discovery">not probed</span>`
      : html`${fmtInt(item.embedded_count)}${item.eligible_tracks ? html` · <span class="text-success">${item.eligible_tracks} eligible</span>` : ""}`}
      ${item.probe_status === "error" ? badge("probe error", "danger") : ""}</td>
    <td data-label="Translation">${decisionBadge(item.translate_status)}<div class="muted small reason">${item.translate_reason}</div></td>
    <td data-label="Extraction">${decisionBadge(item.extract_status)}</td>
  </tr>`);
}

function exportHref(state, fmt) {
  const q = new URLSearchParams({ library: state.lib, format: fmt });
  const f = apiFilters(state);
  if (f.q) q.set("q", f.q);
  f.category.forEach((c) => q.append("category", c));
  for (const key of ["missing_ptbr", "translatable", "extractable", "ambiguous", "probe_error"]) if (f[key]) q.set(key, "true");
  if (f.show) q.set("show", f.show);
  return `/api/library/export?${q}`;
}

function trackTable(item) {
  if (item.embedded === null) {
    return html`<p class="muted">Embedded tracks have not been probed yet. Run <strong>Discover embedded</strong>.</p>`;
  }
  if (!item.embedded.length) return html`<p class="muted">No embedded subtitle streams.</p>`;
  return html`<div class="table-wrap"><table class="table compact">
    <thead><tr><th>Video</th><th>Stream</th><th>Sub #</th><th>Language</th><th>Codec</th><th>Title</th>
      <th>Flags</th><th>Extraction</th><th></th></tr></thead>
    <tbody>${item.embedded.map((t) => html`<tr>
      <td class="small"><span class="truncate" title="${t.video_file}">${t.video_file}</span></td>
      <td>${t.stream_index}</td><td>${t.subtitle_stream_index}</td>
      <td>${t.language_tag || html`<span class="muted">unknown</span>`}
        ${t.raw_language_tag && t.raw_language_tag !== t.language_tag ? html`<span class="muted small"> (${t.raw_language_tag})</span>` : ""}</td>
      <td><code>${t.codec || "?"}</code> ${badge(t.codec_kind, t.codec_kind === "text" ? "info" : t.codec_kind === "image" ? "warning" : "muted")}</td>
      <td class="small wrap">${t.title || "—"}</td>
      <td>${t.is_forced ? badge("forced", "warning") : ""}${t.is_sdh ? badge("SDH/HI", "warning") : ""}</td>
      <td>${t.eligible ? (t.selected ? badge("selected", "success", "CLI default choice") : badge("eligible", "info"))
        : html`<span class="muted small">${t.ineligible_reason || "not eligible"}</span>`}</td>
      <td>${t.eligible ? html`<button class="btn btn-xs" data-extract-track="${t.subtitle_stream_index}" data-video="${t.video_file}">Extract</button>` : ""}</td>
    </tr>`)}</tbody></table></div>`;
}

function detailBody(item) {
  return html`<div class="detail">
    <div class="detail-head">${categoryBadge(item.category)}
      <span class="muted small">Updated ${fmtDate(item.updated_at)}</span></div>
    <dl class="kv">
      <dt>Folder</dt><dd><code>${item.rel_dir || "(library root)"}</code></dd>
      <dt>Video files</dt><dd>${item.video_files.map((v) => html`<code class="block">${v}</code>`)}</dd>
      ${item.kind === "episode" ? html`<dt>Episode</dt><dd>${item.show_name} · ${item.episode_code || "no episode code"}</dd>` : ""}
      <dt>Translation</dt><dd>${decisionBadge(item.translate_status)} ${item.translate_reason}</dd>
      <dt>Extraction</dt><dd>${decisionBadge(item.extract_status)} ${item.extract_reason}</dd>
    </dl>
    ${item.ambiguous.length ? callout("danger", html`<strong>Ambiguous association.</strong> ${item.ambiguous.join("; ")}`) : ""}
    ${item.probe_error ? callout("warning", html`<strong>Probe error:</strong> ${item.probe_error}`) : ""}
    <h3 class="subhead">External subtitles</h3>
    ${item.external.length ? html`<div class="table-wrap"><table class="table compact">
      <thead><tr><th>File</th><th>Language</th><th>Attributes</th><th>Classification</th><th></th></tr></thead>
      <tbody>${item.external.map((s) => html`<tr>
        <td class="small wrap"><code>${s.filename}</code></td>
        <td>${s.language_tag || html`<span class="muted">unlabeled</span>`}</td>
        <td>${s.attributes.length ? s.attributes.map((a) => badge(a, "warning")) : "—"}</td>
        <td class="small">${s.is_brazilian_portuguese ? "PT-BR" : s.is_generic_portuguese ? "Generic PT" : s.is_english ? "English" : s.is_unlabeled ? "Unlabeled" : "Other"}
          ${s.is_specialized_variant ? html` <span class="muted">(specialized, not full coverage)</span>` : ""}</td>
        <td><button class="btn btn-xs" data-translate-file="${s.filename}">Translate…</button></td>
      </tr>`)}</tbody></table></div>` : html`<p class="muted">No external subtitles are associated with this video.</p>`}
    <h3 class="subhead">Embedded subtitles</h3>
    ${trackTable(item)}
    <div class="form-actions">
      <button class="btn" data-plan-extract ${item.extract_status === "ELIGIBLE" ? "" : "disabled"}>${icon("extract")} Plan extraction</button>
      <button class="btn btn-primary" data-plan-translate ${item.translate_status === "TRANSLATE" ? "" : "disabled"}>${icon("translate")} Plan translation</button>
    </div></div>`;
}

export function batchTranslateDialog({ library, selection, settings, onStarted }) {
  const d = settings.defaults;
  const modal = openModal({
    title: "Plan batch translation",
    body: html`<form class="form-grid" data-batch>
      <p class="muted span-2">${selection.label}. The plan is a read-only preview: eligibility, skip reasons,
        output names and cost are computed now and must be confirmed before anything runs.</p>
      <div class="field"><label for="b-model">Model</label><select id="b-model" name="model" data-model-select>
        ${modelOptions(settings.models, d.model)}</select>
        ${modelPriceHint(settings.models, d.model)}</div>
      <div class="field"><label for="b-size">Batch size</label>
        <input id="b-size" name="batch_size" type="number" min="1" max="${settings.max_batch_size}" value="${d.batch_size}" required></div>
      <div class="field"><label for="b-budget">Estimated spending ceiling (USD)</label>
        <input id="b-budget" name="budget" type="number" min="0.01" step="0.01" value="${d.budget_usd ?? ""}" placeholder="No ceiling">
        <small class="muted">Local estimate checked before each file and batch; not an OpenAI billing cap.</small></div>
      <div class="field"><label>Languages</label><div class="static">English → Brazilian Portuguese (pt-BR)</div>
        <small class="muted">Library batches follow the CLI scanner, which recognizes English sources and Portuguese targets.</small></div>
      <label class="check span-2"><input type="checkbox" name="include_variants">
        <span>Include forced/SDH/HI/CC English variants as sources (CLI <code>--include-variants</code>)</span></label>
      <div class="form-actions span-2"><button type="button" class="btn btn-ghost" data-close>Cancel</button>
        <button class="btn btn-primary" type="submit">Preview plan</button></div>
    </form>`,
  });
  const form = $("[data-batch]", modal.content);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const button = $("button[type=submit]", form);
    button.disabled = true;
    button.textContent = "Building plan…";
    try {
      const plan = await api.post("/api/plans/batch-translation", {
        library,
        ...selection.body,
        model: form.model.value,
        batch_size: Number(form.batch_size.value),
        include_variants: form.include_variants.checked,
        budget_usd: form.budget.value ? Number(form.budget.value) : null,
      });
      modal.close();
      confirmPlan(plan, { onStarted });
    } catch (error) {
      button.disabled = false;
      button.textContent = "Preview plan";
      toast(error.message, "danger");
    }
  });
}

export async function planExtraction(library, body, onStarted) {
  try {
    toast("Building extraction plan (probing changed videos)…");
    const plan = await api.post("/api/plans/extraction", { library, ...body });
    confirmPlan(plan, { onStarted });
  } catch (error) {
    toast(error.message, "danger");
  }
}

export async function libraryView(root, params, ctx) {
  const [libraries, settings] = await Promise.all([api.get("/api/libraries"), ctx.settings()]);
  if (!libraries.length) {
    setHTML(root, emptyState("No libraries configured", "Set ST_MOVIES_ROOT / ST_TV_ROOT on the server."));
    return () => {};
  }
  const state = stateFromParams(params, libraries, settings);
  let shows = [];
  let listing = null;
  let controller = null;
  const library = () => libraries.find((l) => l.key === state.lib) || libraries[0];

  setHTML(root, html`<div class="page-header"><div><h1>Library</h1>
      <p class="muted">External and embedded subtitle inventory. Coverage analysis is read-only.</p></div>
      <div class="actions">
        <button class="btn" data-scan="library">${icon("refresh")} Scan</button>
        <button class="btn" data-scan="coverage">${icon("search")} Discover embedded</button>
        <div class="menu"><a class="btn btn-ghost" data-export="json" download>${icon("download")} JSON</a>
          <a class="btn btn-ghost" data-export="csv" download>${icon("download")} CSV</a></div>
      </div></div>
    <nav class="tabs" role="tablist">${libraries.map((l) => html`<button role="tab" class="tab" data-lib="${l.key}"
      aria-selected="${String(l.key === state.lib)}">${icon(l.kind === "tv" ? "tv" : "film")} ${l.label}
      <span class="count">${fmtInt(l.items)}</span></button>`)}</nav>
    <div data-banner></div>
    <div class="toolbar card">
      <div class="search">${icon("search")}<input type="search" placeholder="Search title, file or folder" aria-label="Search"
        value="${state.q}" data-search></div>
      <select data-sort aria-label="Sort">
        ${[["title", "Title"], ["episode", "Show / episode"], ["name", "File name"], ["category", "Coverage"], ["path", "Folder"], ["updated", "Recently updated"]]
          .map(([v, l]) => html`<option value="${v}" ${state.sort === v ? "selected" : ""}>${l}</option>`)}
      </select>
      <button class="btn btn-ghost btn-icon" data-order aria-label="Toggle sort order" title="Toggle sort order">${state.order === "asc" ? "↑" : "↓"}</button>
      <select data-show aria-label="Show" ${library().kind === "tv" ? "" : "hidden"}><option value="">All shows</option></select>
      <div class="chips" role="group" aria-label="Coverage filter">${CATEGORY_ORDER.map((c) => html`<button class="chip tone-${CATEGORY[c].tone}"
        data-cat="${c}" aria-pressed="${String(state.categories.includes(c))}">${CATEGORY[c].label}</button>`)}</div>
      <div class="chips" role="group" aria-label="Quick filters">${QUICK_FILTERS.map(([k, l]) => html`<button class="chip"
        data-quick="${k}" aria-pressed="${String(state[k])}">${l}</button>`)}</div>
    </div>
    <div class="selection-bar" data-selection hidden></div>
    <div class="card table-card"><div data-table aria-live="polite"></div></div>
    <div class="pagination" data-pages></div>`);

  const banner = $("[data-banner]", root);
  const table = $("[data-table]", root);
  const pages = $("[data-pages]", root);
  const selectionBar = $("[data-selection]", root);

  const renderBanner = () => {
    const lib = library();
    const notes = [];
    if (lib.freshness === "unavailable") notes.push(callout("info", "This library has not been scanned yet. Run a scan to build the inventory."));
    if (lib.freshness === "stale") notes.push(callout("warning", html`Showing the last valid inventory
      (${lib.last_successful_scan ? fmtDate(lib.last_successful_scan.finished_at) : "unknown"}). It may be out of date
      because the last scan failed or the NAS is unavailable.`));
    if (lib.freshness === "partial") notes.push(callout("warning", html`The last scan completed with
      ${lib.last_successful_scan.errors.length} problem(s); some folders may be missing.`));
    setHTML(banner, html`<div class="banner-row"><span>${freshnessBadge(lib)}</span>
      <span class="muted small">${lib.last_successful_scan ? `${fmtInt(lib.last_successful_scan.items)} items · ${fmtInt(lib.last_successful_scan.directories)} folders` : ""}</span></div>${notes}`);
    for (const a of $all("[data-export]", root)) a.href = exportHref(state, a.dataset.export);
  };

  const renderSelection = () => {
    const count = state.allMatching ? listing?.total || 0 : state.selected.size;
    selectionBar.hidden = count === 0 && !(listing && listing.total);
    setHTML(selectionBar, html`<span><strong>${fmtInt(count)}</strong> selected</span>
      ${listing && listing.total ? html`<button class="btn btn-xs btn-ghost" data-select-all>${state.allMatching ? "Select page items only" : `Select all ${fmtInt(listing.total)} matching`}</button>` : ""}
      ${count ? html`<button class="btn btn-xs btn-ghost" data-clear>Clear</button>
        <span class="spacer"></span>
        <button class="btn btn-sm" data-bulk-extract>${icon("extract")} Plan extraction</button>
        <button class="btn btn-sm btn-primary" data-bulk-translate>${icon("translate")} Plan translation</button>` : ""}`);
  };

  const load = async () => {
    syncUrl(state);
    renderBanner();
    if (controller) controller.abort();
    controller = new AbortController();
    setHTML(table, html`<div class="loading">Loading…</div>`);
    try {
      listing = await api.get("/api/library/items", {
        ...apiFilters(state), sort: state.sort, order: state.order, page: state.page, page_size: state.page_size,
      }, controller.signal);
    } catch (error) {
      if (error.name === "AbortError") return;
      setHTML(table, errorBox(error.message));
      return;
    }
    if (!listing.items.length) {
      setHTML(table, emptyState("Nothing matches", library().items ? "Adjust the filters or search." : "Scan the library to populate the inventory."));
    } else {
      setHTML(table, html`<div class="table-wrap"><table class="table stack">
        <thead><tr><th class="col-check"><input type="checkbox" data-select-page aria-label="Select page"></th>
          <th>${library().kind === "tv" ? "Episode" : "Movie"}</th><th>Coverage</th><th>External</th><th>Embedded</th>
          <th>Translation</th><th>Extraction</th></tr></thead>
        <tbody>${rows(listing.items, state)}</tbody></table></div>`);
    }
    setHTML(pages, listing.pages > 1 ? html`<button class="btn btn-sm" data-page="${state.page - 1}" ${state.page <= 1 ? "disabled" : ""}>Previous</button>
      <span class="muted">Page ${state.page} of ${listing.pages} · ${fmtInt(listing.total)} items</span>
      <button class="btn btn-sm" data-page="${state.page + 1}" ${state.page >= listing.pages ? "disabled" : ""}>Next</button>`
      : html`<span class="muted">${fmtInt(listing.total)} items</span>`);
    renderSelection();
  };

  const loadShows = async () => {
    const select = $("[data-show]", root);
    if (library().kind !== "tv") {
      select.hidden = true;
      return;
    }
    shows = await api.get("/api/library/shows", { library: state.lib });
    select.hidden = false;
    setHTML(select, html`<option value="">All shows</option>${shows.map((s) => html`<option value="${s.show_name}"
      ${s.show_name === state.show ? "selected" : ""}>${s.show_name} (${s.episodes})</option>`)}`);
  };

  const selectionPayload = () => {
    if (state.allMatching) {
      return { label: `${fmtInt(listing.total)} matching items`, body: { all_matching: filterBody(state) } };
    }
    return { label: `${fmtInt(state.selected.size)} selected items`, body: { item_ids: [...state.selected] } };
  };

  const started = (job) => navigate(`/jobs/${job.id}`);

  const openDetail = async (id) => {
    let item;
    try {
      item = await api.get(`/api/library/items/${id}`);
    } catch (error) {
      toast(error.message, "danger");
      return;
    }
    const modal = openModal({ title: item.kind === "episode" ? `${item.show_name} · ${item.display_name}` : item.title, wide: true, body: detailBody(item) });
    on(modal.content, "click", "[data-translate-file]", (_ev, el) => {
      modal.close();
      navigate(`/translate?lib=${encodeURIComponent(item.library)}&item=${item.id}&file=${encodeURIComponent(el.dataset.translateFile)}`);
    });
    on(modal.content, "click", "[data-extract-track]", (_ev, el) => {
      modal.close();
      planExtraction(item.library, {
        item_ids: [item.id],
        track_overrides: { [String(item.id)]: { [el.dataset.video]: Number(el.dataset.extractTrack) } },
      }, started);
    });
    on(modal.content, "click", "[data-plan-extract]", () => {
      modal.close();
      planExtraction(item.library, { item_ids: [item.id] }, started);
    });
    on(modal.content, "click", "[data-plan-translate]", () => {
      modal.close();
      batchTranslateDialog({ library: item.library, selection: { label: "1 item", body: { item_ids: [item.id] } }, settings, onStarted: started });
    });
  };

  const reload = debounce(() => {
    state.page = 1;
    load();
  }, 300);

  const offs = [
    on(root, "input", "[data-search]", (_ev, el) => {
      state.q = el.value.trim();
      reload();
    }),
    on(root, "change", "[data-sort]", (_ev, el) => {
      state.sort = el.value;
      load();
    }),
    on(root, "change", "[data-show]", (_ev, el) => {
      state.show = el.value;
      state.page = 1;
      load();
    }),
    on(root, "click", "[data-order]", (_ev, el) => {
      state.order = state.order === "asc" ? "desc" : "asc";
      el.textContent = state.order === "asc" ? "↑" : "↓";
      load();
    }),
    on(root, "click", "[data-cat]", (_ev, el) => {
      const c = el.dataset.cat;
      state.categories = state.categories.includes(c) ? state.categories.filter((x) => x !== c) : [...state.categories, c];
      el.setAttribute("aria-pressed", state.categories.includes(c));
      state.page = 1;
      load();
    }),
    on(root, "click", "[data-quick]", (_ev, el) => {
      const key = el.dataset.quick;
      state[key] = !state[key];
      el.setAttribute("aria-pressed", state[key]);
      state.page = 1;
      load();
    }),
    on(root, "click", "[data-lib]", (_ev, el) => {
      navigate(`/library?lib=${el.dataset.lib}`);
    }),
    on(root, "click", "[data-page]", (_ev, el) => {
      state.page = Number(el.dataset.page);
      load();
      root.scrollIntoView({ behavior: "smooth", block: "start" });
    }),
    on(root, "change", "[data-select]", (_ev, el) => {
      const id = Number(el.dataset.select);
      if (el.checked) state.selected.add(id);
      else state.selected.delete(id);
      el.closest("tr").classList.toggle("selected", el.checked);
      renderSelection();
    }),
    on(root, "change", "[data-select-page]", (_ev, el) => {
      for (const item of listing.items) {
        if (el.checked) state.selected.add(item.id);
        else state.selected.delete(item.id);
      }
      for (const box of $all("[data-select]", table)) {
        box.checked = el.checked;
        box.closest("tr").classList.toggle("selected", el.checked);
      }
      renderSelection();
    }),
    on(root, "click", "[data-select-all]", () => {
      state.allMatching = !state.allMatching;
      load();
    }),
    on(root, "click", "[data-clear]", () => {
      state.selected.clear();
      state.allMatching = false;
      load();
    }),
    on(root, "click", "[data-open]", (_ev, el) => openDetail(Number(el.dataset.open))),
    on(root, "click", "[data-bulk-translate]", () => {
      batchTranslateDialog({ library: state.lib, selection: selectionPayload(), settings, onStarted: started });
    }),
    on(root, "click", "[data-bulk-extract]", () => {
      planExtraction(state.lib, selectionPayload().body, started);
    }),
    on(root, "click", "[data-scan]", async (_ev, el) => {
      el.disabled = true;
      try {
        const result = await api.post("/api/scans", { libraries: [state.lib], kind: el.dataset.scan });
        toast(result.created ? `Scan job #${result.job_id} queued` : `A scan is already running (job #${result.job_id})`, "success");
        navigate(`/jobs/${result.job_id}`);
      } catch (error) {
        toast(error.message, "danger");
      } finally {
        el.disabled = false;
      }
    }),
  ];

  await loadShows().catch(() => {});
  await load();
  return () => {
    if (controller) controller.abort();
    offs.forEach((off) => off());
  };
}
