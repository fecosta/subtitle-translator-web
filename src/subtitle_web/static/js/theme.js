// Per-browser interface preferences (theme, sidebar). Stored in localStorage only:
// no server or database dependency, and blocked storage simply means "not remembered".
const THEME_KEY = "st-theme";
const SIDEBAR_KEY = "st-sidebar";

export function readPref(key, fallback = null) {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

export function writePref(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Private browsing or blocked storage: the preference is not remembered.
  }
}

export function currentTheme() {
  const theme = readPref(THEME_KEY, "system");
  return theme === "light" || theme === "dark" ? theme : "system";
}

export function applyTheme(theme = currentTheme()) {
  const root = document.documentElement;
  if (theme === "light" || theme === "dark") root.dataset.theme = theme;
  else delete root.dataset.theme;
  writePref(THEME_KEY, theme);
}

export const THEMES = [
  ["system", "monitor", "System"],
  ["light", "sun", "Light"],
  ["dark", "moon", "Dark"],
];

export function sidebarCollapsed() {
  return readPref(SIDEBAR_KEY) === "collapsed";
}

export function setSidebarCollapsed(collapsed) {
  writePref(SIDEBAR_KEY, collapsed ? "collapsed" : "expanded");
}
