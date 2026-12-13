import { state } from "./state.js";

const conditionalGetCache = new Map();
const MAX_CONDITIONAL_CACHE_ENTRIES = 64;
const DEFAULT_GET_TIMEOUT_MS = 20000;
const DEFAULT_MUTATION_TIMEOUT_MS = 30000;

function fetchWithTimeout(url, options = {}, timeoutMs = 0) {
  const effectiveTimeout = Number(timeoutMs) > 0 ? Number(timeoutMs) : 0;
  if (!effectiveTimeout || typeof AbortController !== "function") {
    return fetch(url, options);
  }
  const controller = new AbortController();
  const externalSignal = options.signal;
  let timedOut = false;
  const onExternalAbort = () => controller.abort(externalSignal?.reason);
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort(externalSignal.reason);
    } else {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, effectiveTimeout);
  return fetch(url, { ...options, signal: controller.signal })
    .catch((err) => {
      if (timedOut) {
        const timeoutErr = new Error(`Request timed out after ${Math.round(effectiveTimeout / 1000)}s`);
        timeoutErr.name = "TimeoutError";
        throw timeoutErr;
      }
      throw err;
    })
    .finally(() => {
      clearTimeout(timer);
      if (externalSignal) externalSignal.removeEventListener("abort", onExternalAbort);
    });
}

export function adminQuery() {
  // Compatibility stub: the backend ignores ?admin_key= unless
  // server.allow_query_admin_key is enabled, and putting the raw key in the
  // URL leaks it into server access logs, PROXY_DEBUG dumps, and any
  // reverse-proxy logs in between. Auth goes via the X-Admin-Key header.
  return "";
}

export function withAdmin(path) {
  // Never append the admin key to the URL — every request already carries it
  // in the X-Admin-Key header (see apiGet/apiPost/apiPatch and the two raw
  // fetch call sites in app.js).
  return path;
}

export async function apiGet(path, { signal, cache = false, timeoutMs = DEFAULT_GET_TIMEOUT_MS } = {}) {
  const url = withAdmin(path);
  const cached = cache ? conditionalGetCache.get(url) : null;
  const headers = state.adminKey ? { "X-Admin-Key": state.adminKey } : {};
  if (cached?.etag) headers["If-None-Match"] = cached.etag;
  const resp = await fetchWithTimeout(url, { headers, signal }, timeoutMs);
  if (resp.status === 304 && cached) return cached.data;
  const data = await readJson(resp);
  if (!resp.ok) throw new Error(errorMessage(data, resp.status));
  if (cache) {
    const etag = resp.headers.get("ETag");
    if (etag) {
      if (conditionalGetCache.size >= MAX_CONDITIONAL_CACHE_ENTRIES && !conditionalGetCache.has(url)) {
        const oldestKey = conditionalGetCache.keys().next().value;
        if (oldestKey !== undefined) conditionalGetCache.delete(oldestKey);
      }
      conditionalGetCache.set(url, { etag, data });
    }
  }
  return data;
}

export async function apiPost(path, body, { timeoutMs = DEFAULT_MUTATION_TIMEOUT_MS } = {}) {
  const resp = await fetchWithTimeout(withAdmin(path), {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(state.adminKey ? { "X-Admin-Key": state.adminKey } : {}),
    },
    body: JSON.stringify(body || {}),
  }, timeoutMs);
  const data = await readJson(resp);
  if (!resp.ok) throw new Error(errorMessage(data, resp.status));
  return data;
}

export async function apiPatch(path, body, { timeoutMs = DEFAULT_MUTATION_TIMEOUT_MS } = {}) {
  const resp = await fetchWithTimeout(withAdmin(path), {
    method: "PATCH",
    headers: {
      "Content-Type": "application/json",
      ...(state.adminKey ? { "X-Admin-Key": state.adminKey } : {}),
    },
    body: JSON.stringify(body || {}),
  }, timeoutMs);
  const data = await readJson(resp);
  if (!resp.ok) throw new Error(errorMessage(data, resp.status));
  return data;
}

export async function readJson(resp) {
  try {
    return await resp.json();
  } catch (_err) {
    return {};
  }
}

export function errorMessage(data, status) {
  return data?.error?.message || `HTTP ${status}`;
}

