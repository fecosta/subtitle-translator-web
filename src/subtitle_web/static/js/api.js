// Same-origin JSON API client. Never hardcodes a host: every request is relative.

let csrfToken = null;
let unauthorizedHandler = () => {};

export class ApiError extends Error {
  constructor(status, message, data) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

export function setCsrf(token) {
  csrfToken = token;
}

export function onUnauthorized(handler) {
  unauthorizedHandler = handler;
}

export async function request(path, { method = "GET", body, form, params, signal } = {}) {
  let url = path;
  if (params) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null || value === "" || value === false) continue;
      if (Array.isArray(value)) value.forEach((v) => query.append(key, v));
      else query.append(key, value === true ? "true" : value);
    }
    const qs = query.toString();
    if (qs) url += `?${qs}`;
  }
  const headers = { Accept: "application/json" };
  let payload;
  if (form) {
    payload = form;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  if (method !== "GET" && csrfToken) headers["X-CSRF-Token"] = csrfToken;

  let response;
  try {
    response = await fetch(url, { method, headers, body: payload, credentials: "same-origin", signal });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError(0, "The server could not be reached. Check the network or Tailscale connection.");
  }
  const type = response.headers.get("content-type") || "";
  // A request cancelled while its body is read must reject as aborted, never resolve
  // to null: callers treat a resolved value as the current, complete response.
  const data = type.includes("application/json")
    ? await response.json().catch((error) => {
      if (error.name === "AbortError" || signal?.aborted) throw error;
      return null;
    })
    : await response.text();
  if (signal?.aborted) throw new DOMException("The request was aborted.", "AbortError");
  if (response.status === 401 && !path.endsWith("/login")) {
    unauthorizedHandler();
  }
  if (!response.ok) {
    const detail = data && typeof data === "object" ? data.detail : null;
    throw new ApiError(response.status, detail || `Request failed (${response.status})`, data);
  }
  return data;
}

export const api = {
  get: (path, params, signal) => request(path, { params, signal }),
  post: (path, body) => request(path, { method: "POST", body: body ?? {} }),
  put: (path, body) => request(path, { method: "PUT", body }),
  del: (path) => request(path, { method: "DELETE" }),
  upload: (path, form) => request(path, { method: "POST", form }),
};
