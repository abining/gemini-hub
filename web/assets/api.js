/**
 * Same-origin API client for Gemini Hub.
 * Security invariants:
 * - Never writes secrets, CSRF tokens, or API keys to localStorage / sessionStorage.
 * - Sends X-CSRF-Token on all state-changing requests.
 * - Surfaces 401 session expiry through onUnauthorized callback.
 */

export class ApiError extends Error {
  constructor(message, { status = 0, code = null, retryAfter = null, payload = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
    this.payload = payload;
  }
}

export function extractErrorMessage(payload, fallbackStatus) {
  if (payload && typeof payload === "object") {
    if (payload.error && typeof payload.error === "object" && typeof payload.error.message === "string") {
      return {
        message: payload.error.message,
        code: typeof payload.error.code === "string" || typeof payload.error.code === "number"
          ? String(payload.error.code)
          : null,
      };
    }
    if (typeof payload.detail === "string" && payload.detail.trim()) {
      return { message: payload.detail, code: null };
    }
    if (typeof payload.message === "string" && payload.message.trim()) {
      return { message: payload.message, code: null };
    }
  }
  if (typeof payload === "string" && payload.trim()) {
    return { message: payload.trim().slice(0, 300), code: null };
  }
  return { message: fallbackStatus ? `请求失败（HTTP ${fallbackStatus}）` : "网络请求失败", code: null };
}

export function parseRetryAfter(headerVal) {
  if (!headerVal) return null;
  const num = Number(headerVal);
  if (Number.isFinite(num) && num > 0) {
    return Math.ceil(num);
  }
  return null;
}

export function createApiClient({ fetchImpl = null, onUnauthorized = null } = {}) {
  let csrfToken = null;
  const doFetch = fetchImpl || ((...args) => globalThis.fetch(...args));

  function setCsrfToken(token) {
    csrfToken = typeof token === "string" && token.length > 0 ? token : null;
  }

  function getCsrfToken() {
    return csrfToken;
  }

  async function request(path, options = {}) {
    const {
      method = "GET",
      body = undefined,
      headers = {},
      signal = undefined,
      expectBlob = false,
      skipUnauthorizedHook = false,
    } = options;

    const upperMethod = String(method).toUpperCase();
    const reqHeaders = new Headers(headers);
    const isWrite = !["GET", "HEAD", "OPTIONS"].includes(upperMethod);

    if (isWrite && csrfToken) {
      reqHeaders.set("X-CSRF-Token", csrfToken);
    }

    let reqBody = body;
    if (body !== undefined && body !== null && typeof body === "object" && !(body instanceof FormData)) {
      if (!reqHeaders.has("Content-Type")) {
        reqHeaders.set("Content-Type", "application/json");
      }
      reqBody = JSON.stringify(body);
    }

    const res = await doFetch(path, {
      method: upperMethod,
      headers: reqHeaders,
      body: reqBody,
      credentials: "same-origin",
      signal,
    });

    const retryAfter = parseRetryAfter(res.headers.get("Retry-After"));

    if (!res.ok) {
      let parsed = null;
      const ctype = res.headers.get("content-type") || "";
      try {
        if (ctype.includes("application/json")) {
          parsed = await res.json();
        } else {
          parsed = await res.text();
        }
      } catch {
        parsed = null;
      }
      const { message, code } = extractErrorMessage(parsed, res.status);
      if (res.status === 401 && !skipUnauthorizedHook && typeof onUnauthorized === "function") {
        onUnauthorized(message);
      }
      throw new ApiError(message, {
        status: res.status,
        code,
        retryAfter,
        payload: parsed,
      });
    }

    if (expectBlob) {
      return res;
    }

    if (res.status === 204) {
      return null;
    }

    const contentType = res.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      return res.json();
    }
    return res.text();
  }

  return {
    setCsrfToken,
    getCsrfToken,
    request,
    get: (path, opts = {}) => request(path, { ...opts, method: "GET" }),
    post: (path, body, opts = {}) => request(path, { ...opts, method: "POST", body }),
    patch: (path, body, opts = {}) => request(path, { ...opts, method: "PATCH", body }),
    del: (path, opts = {}) => request(path, { ...opts, method: "DELETE" }),
  };
}
