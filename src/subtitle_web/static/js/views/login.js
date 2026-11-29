import { api } from "../api.js";
import { errorBox } from "../components.js";
import { $, html, setHTML } from "../dom.js";
import { icon } from "../icons.js";

export function renderLogin(root, { authConfigured, onLogin }) {
  setHTML(root, html`<main class="login-screen" id="main">
    <form class="login-card card" novalidate>
      <div class="brand brand-large">${icon("translate", { size: 30 })}<span>Subtitle Translator</span></div>
      <p class="muted">Sign in to manage subtitles on the homelab.</p>
      ${authConfigured ? "" : errorBox(html`The administrator password is not configured on the server.
        Set <code>ST_ADMIN_PASSWORD_HASH_FILE</code> (see the deployment guide) and restart the container.`)}
      <div class="field"><label for="username">Username</label>
        <input id="username" name="username" autocomplete="username" required value="admin"></div>
      <div class="field"><label for="password">Password</label>
        <input id="password" name="password" type="password" autocomplete="current-password" required></div>
      <div class="login-error" aria-live="assertive"></div>
      <button class="btn btn-primary btn-block" type="submit" ${authConfigured ? "" : "disabled"}>Sign in</button>
    </form></main>`);
  const form = $("form", root);
  $("#password", root).focus();
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const button = $("button[type=submit]", form);
    const errorRegion = $(".login-error", form);
    button.disabled = true;
    setHTML(errorRegion, "");
    try {
      const result = await api.post("/api/login", {
        username: form.username.value.trim(),
        password: form.password.value,
      });
      onLogin(result);
    } catch (error) {
      setHTML(errorRegion, errorBox(error.message));
      form.password.select();
    } finally {
      button.disabled = false;
    }
  });
}
