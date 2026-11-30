// Loaded synchronously in <head> (CSP forbids inline scripts) so an explicit
// light/dark choice is applied before the first paint: no theme flash.
(function () {
  try {
    var theme = localStorage.getItem("st-theme");
    if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
  } catch (e) {
    // Storage unavailable: follow the system preference.
  }
})();
