// Safe HTML templating: every interpolated value is escaped unless it is a
// SafeHTML produced by `html` itself. Media names, subtitle text and server
// messages are untrusted and must never be inserted as raw HTML.

export class SafeHTML {
  constructor(value) {
    this.value = value;
  }
  toString() {
    return this.value;
  }
}

const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" };

export function escapeHtml(value) {
  return String(value).replace(/[&<>"'`]/g, (ch) => ESCAPES[ch]);
}

function renderValue(value) {
  if (value === null || value === undefined || value === false) return "";
  if (value instanceof SafeHTML) return value.value;
  if (Array.isArray(value)) return value.map(renderValue).join("");
  return escapeHtml(value);
}

export function html(strings, ...values) {
  let out = strings[0];
  for (let i = 0; i < values.length; i += 1) {
    out += renderValue(values[i]) + strings[i + 1];
  }
  return new SafeHTML(out);
}

export function raw(trustedMarkup) {
  // Only for static markup authored in this codebase (icons).
  return new SafeHTML(trustedMarkup);
}

export function applyStyles(element) {
  // CSP forbids inline style attributes; widths travel as data-* and are set via CSSOM.
  for (const el of element.querySelectorAll("[data-pct]")) el.style.setProperty("--pct", `${el.dataset.pct}%`);
  for (const el of element.querySelectorAll("[data-w]")) el.style.setProperty("--w", `${el.dataset.w}%`);
  for (const el of element.querySelectorAll("[data-x]")) el.style.setProperty("--x", `${el.dataset.x}%`);
}

export function setHTML(element, content) {
  element.innerHTML = renderValue(content);
  applyStyles(element);
}

export function $(selector, root = document) {
  return root.querySelector(selector);
}

export function $all(selector, root = document) {
  return Array.from(root.querySelectorAll(selector));
}

export function on(root, event, selector, handler) {
  const listener = (ev) => {
    const target = ev.target.closest(selector);
    if (target && root.contains(target)) handler(ev, target);
  };
  root.addEventListener(event, listener);
  return () => root.removeEventListener(event, listener);
}

export function debounce(fn, wait = 250) {
  let timer = null;
  const debounced = (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
  debounced.cancel = () => clearTimeout(timer);
  return debounced;
}

/**
 * Re-render `root` (polling refreshes) without losing keyboard focus: the element
 * that had focus is found again by id, or by all of its data-* attributes and href.
 * Focus is restored only when exactly one element matches, never to a look-alike.
 */
export function rerender(root, markup) {
  const active = document.activeElement;
  let selector = null;
  if (active && active !== document.body && root.contains(active)) {
    if (active.id) selector = `#${CSS.escape(active.id)}`;
    else {
      const keys = [...active.attributes].filter((a) => a.name.startsWith("data-") || a.name === "href");
      if (keys.length) {
        selector = active.tagName.toLowerCase() + keys.map((a) => `[${a.name}="${CSS.escape(a.value)}"]`).join("");
      }
    }
  }
  setHTML(root, markup);
  if (!selector) return;
  const matches = root.querySelectorAll(selector);
  if (matches.length === 1) matches[0].focus({ preventScroll: true });
}

export function randomKey() {
  // crypto.randomUUID is unavailable on plain-HTTP LAN origins; getRandomValues is not.
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

// ---------------------------------------------------------------- formatting

const integer = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });

export function fmtInt(value) {
  if (value === null || value === undefined) return "—";
  return integer.format(value);
}

export function fmtUSD(value, { unknown = "unknown" } = {}) {
  if (value === null || value === undefined) return unknown;
  if (value === 0) return "$0.00";
  if (Math.abs(value) < 0.01) return `$${value.toFixed(4)}`;
  if (Math.abs(value) < 1) return `$${value.toFixed(3)}`;
  return `$${value.toFixed(2)}`;
}

export function fmtDate(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString(undefined, {
    year: "numeric", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

export function fmtRelative(ts) {
  if (!ts) return "never";
  const seconds = Math.round(Date.now() / 1000 - ts);
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 36) return `${hours} h ago`;
  const days = Math.round(hours / 24);
  return `${days} d ago`;
}

export function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function percent(done, total) {
  if (!total) return 0;
  return Math.max(0, Math.min(100, Math.round((done / total) * 100)));
}

export function parseHash() {
  const hash = location.hash.replace(/^#\/?/, "");
  const [path, query = ""] = hash.split("?");
  const parts = path.split("/").filter(Boolean);
  return { parts, params: new URLSearchParams(query) };
}

export function navigate(path) {
  if (location.hash !== `#${path}`) location.hash = path;
}
