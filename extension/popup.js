/* Gemini Hub Cookie 导入扩展（Manifest V3）
 *
 * 显式授权与安全边界：
 * - 无后台脚本，仅在用户显式点击按钮时执行；
 * - 仅允许在活动的 https://gemini.google.com 标签页通过两次定向 chrome.cookies.get
 *   读取 __Secure-1PSID 与可选 __Secure-1PSIDTS；
 * - 严格按活动标签页所属 cookie storeId 读取（普通 / 无痕窗口互不串用，找不到 store 直接失败）；
 * - 仅向用户填报的 HTTPS 或本机回环 HTTP 目标源申请单源运行时权限；
 * - 上传采用 credentials: 'omit' 与 redirect: 'error'；
 * - 绝不持久化或打印 Cookie 与配对令牌。
 *
 * Reference attribution: UX and active-tab cookie-store lookup adapted from
 * czg86389-hub/muse2api (MIT, Copyright 2026 MUSE2API Authors).
 */

const $ = (id) => document.getElementById(id);
const STORE = "gemini_hub_ext_cfg";
const LANG_STORE = "gemini_hub_ext_lang";
const GEMINI_ORIGIN = "https://gemini.google.com";
const GEMINI_COOKIE_URL = "https://gemini.google.com/";
const ALLOWED_COOKIES = ["__Secure-1PSID", "__Secure-1PSIDTS"];
const REQUIRED_COOKIES = ["__Secure-1PSID"];
const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);

const LANG = (() => {
  try {
    if (typeof localStorage !== "undefined") {
      const v = localStorage.getItem(LANG_STORE);
      if (v === "zh" || v === "en") return v;
    }
  } catch (e) { /* ignore */ }
  const navLang = typeof navigator !== "undefined" ? (navigator.language || "") : "";
  return /^zh\b/i.test(navLang) ? "zh" : "en";
})();

class SafeExtensionError extends Error {
  constructor(message) {
    super(message);
    this.name = "SafeExtensionError";
    this.isSafeExtensionError = true;
  }
}

const I18N_EN = {
  "Gemini Hub Cookie 导入": "Gemini Hub Cookie Import",
  "仅在您显式点击时，把当前 Gemini 标签页会话导入您的 Gemini Hub 服务。":
    "Explicitly import the active Gemini tab session into your Gemini Hub service on click.",
  "服务地址（仅限 HTTPS 或本机回环 HTTP）": "Service URL (HTTPS or loopback HTTP only)",
  "一次性配对令牌（5 分钟有效，不持久化）": "One-use pairing token (5 min TTL, never persisted)",
  "账号标签（可选，仅新建账号生效）": "Account label (optional, new account only)",
  "例如：主账号 A": "e.g. Primary Account A",
  "读取当前 Gemini 标签页并导入": "Read active Gemini tab & import",
  "请先填写服务地址": "Please enter the Gemini Hub service URL first.",
  "服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。":
    "Invalid service URL. Use an https:// or loopback http:// origin without URL credentials, query (?), fragment (#), or extra path.",
  "非本机回环地址必须使用 HTTPS。": "Non-loopback destinations must use HTTPS.",
  "请先填写一次性配对令牌。": "Please enter the one-use pairing token.",
  "请先打开并切换到 https://gemini.google.com 标签页后再点击导入。":
    "Switch to an active https://gemini.google.com tab before importing.",
  "未获得目标服务地址的访问权限，已中止导入。":
    "Origin permission was not granted for the selected destination; import cancelled.",
  "无法确认当前活动标签页的 Cookie 存储区。请在已打开 Gemini 的同一窗口重试；无痕/InPrivate 窗口需先在扩展详情中开启「允许在无痕模式下运行」。":
    "Cannot identify the active tab cookie store. Retry in the Gemini window, and enable Incognito/InPrivate access in extension settings if needed.",
  "未在当前窗口的 Cookie 存储区中读到 __Secure-1PSID。\n请确认您已在当前浏览器窗口登录 https://gemini.google.com。":
    "__Secure-1PSID was not found in the active window cookie store.\nMake sure you are signed in to https://gemini.google.com in this browser window.",
  "读取到的 Cookie 值格式无效，已中止导入。": "The read cookie value format is invalid; import aborted.",
  "正在读取当前{window}窗口的 Gemini 会话 Cookie…":
    "Reading Gemini cookies from the current {window} window…",
  "正在上传到 {base} …": "Uploading to {base} …",
  "无痕/InPrivate": "Incognito/InPrivate",
  "普通": "regular",
  "服务端发生重定向，出于安全原因已拒绝本次上传。":
    "Server attempted a redirect; upload rejected for security.",
  "配对令牌无效、已过期或已使用。\n请返回 Gemini Hub 管理后台重新生成一次性配对令牌。":
    "Pairing token is invalid, expired, or already used.\nGenerate a new one-use pairing token in Gemini Hub Admin.",
  "提交的 Cookie 格式不符合要求（仅接受 __Secure-1PSID 与可选 __Secure-1PSIDTS）。":
    "Cookie payload was rejected (only __Secure-1PSID and optional __Secure-1PSIDTS are accepted).",
  "请求被服务端拒绝（HTTP 403）。": "Request rejected by server (HTTP 403).",
  "未找到导入接口或绑定账号不存在（HTTP 404）。":
    "Import endpoint or bound target account was not found (HTTP 404).",
  "请求过于频繁（HTTP 429），请稍后重试。": "Too many requests (HTTP 429). Try again later.",
  "导入失败（HTTP {status}），请检查服务状态后重试。":
    "Import failed (HTTP {status}). Check service health and retry.",
  "服务端返回了无效响应，未能确认导入结果，请确认服务地址是否为 Gemini Hub。":
    "Server returned an invalid response; import could not be confirmed. Verify the Gemini Hub service URL.",
  "网络或权限请求失败，请检查服务地址、HTTPS 证书或连通性。":
    "Network or permission request failed. Check the service URL, HTTPS certificate, and connectivity.",
  "新建已禁用账号（需探测后手动启用）": "Created disabled account (probe and enable manually)",
  "已刷新现有账号 Cookie（原有配置已保留）": "Refreshed existing account cookies (settings preserved)",
  "包含": "Included",
  "不含": "Without",
  "（未知）": "(unknown)",
  "✓ 已保存（未验证）\n账号：{label} ({id})\n模式：{mode}\n凭据：{cookies}\nCookie 来源：当前{window}窗口\n\n重要提示：导入成功仅代表 Cookie 已加密保存，不代表账号已通过验证。\n请前往 Gemini Hub 管理后台「账号池管理」执行「探测」，确认可用后手动启用账号。":
    "✓ Saved (unverified)\nAccount: {label} ({id})\nMode: {mode}\nCredentials: {cookies}\nCookie source: current {window} window\n\nImportant: Import success only means cookies were encrypted and saved, not verified.\nGo to Gemini Hub Admin -> Account Pool, run Probe, and manually enable the account.",
};

function t(key, vars) {
  let out = key;
  if (LANG === "en" && Object.prototype.hasOwnProperty.call(I18N_EN, key)) {
    out = I18N_EN[key];
  }
  if (vars) {
    out = out.replace(/\{(\w+)\}/g, (m, k) => (Object.prototype.hasOwnProperty.call(vars, k) ? String(vars[k]) : m));
  }
  return out;
}

function setLang(v) {
  const next = v === "en" ? "en" : "zh";
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem(LANG_STORE, next);
    }
  } catch (e) { /* ignore */ }
  if (typeof location !== "undefined" && typeof location.reload === "function") {
    location.reload();
  }
}

function applyLang() {
  const langSel = $("langSel");
  if (langSel) langSel.value = LANG;

  const isEn = LANG === "en";
  if ($("stepsZh")) $("stepsZh").classList.toggle("is-hidden", isEn);
  if ($("stepsEn")) $("stepsEn").classList.toggle("is-hidden", !isEn);
  if ($("footZh")) $("footZh").classList.toggle("is-hidden", isEn);
  if ($("footEn")) $("footEn").classList.toggle("is-hidden", !isEn);

  if (!isEn) return;
  if (document.documentElement) document.documentElement.lang = "en";
  if (document.title) document.title = t(document.title);
  if (typeof document.querySelectorAll === "function") {
    document.querySelectorAll("[data-i18n-text]").forEach((el) => {
      el.textContent = t(el.textContent.trim());
    });
    document.querySelectorAll("[placeholder]").forEach((el) => {
      el.placeholder = t(el.placeholder);
    });
  }
}

function showLog(text, cls) {
  const el = $("log");
  if (!el) return;
  el.className = cls ? `log ${cls}` : "log";
  el.textContent = text;
}

function validateDestination(raw) {
  if (typeof raw !== "string") {
    throw new SafeExtensionError(t("请先填写服务地址"));
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    throw new SafeExtensionError(t("请先填写服务地址"));
  }
  if (/\s/.test(trimmed) || trimmed.includes("?") || trimmed.includes("#")) {
    throw new SafeExtensionError(
      t("服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。")
    );
  }
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^/]*@/.test(trimmed)) {
    throw new SafeExtensionError(
      t("服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。")
    );
  }

  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch (e) {
    throw new SafeExtensionError(
      t("服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。")
    );
  }

  if (parsed.username || parsed.password || parsed.search || parsed.hash) {
    throw new SafeExtensionError(
      t("服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。")
    );
  }
  if (parsed.pathname !== "/") {
    throw new SafeExtensionError(
      t("服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。")
    );
  }

  if (parsed.protocol === "https:") {
    if (!parsed.hostname) {
      throw new SafeExtensionError(
        t("服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。")
      );
    }
  } else if (parsed.protocol === "http:") {
    if (!LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) {
      throw new SafeExtensionError(t("非本机回环地址必须使用 HTTPS。"));
    }
  } else {
    throw new SafeExtensionError(
      t("服务地址格式无效，请使用完整的 https:// 或本机回环 http:// 地址，且不要包含账号密码、查询参数（?）、锚点（#）或额外路径。")
    );
  }

  return {
    baseUrl: parsed.origin,
    permissionOrigin: `${parsed.protocol}//${parsed.hostname}/*`,
  };
}

function verifyActiveGeminiTab(tab) {
  if (!tab || typeof tab.id !== "number" || typeof tab.url !== "string") {
    throw new SafeExtensionError(t("请先打开并切换到 https://gemini.google.com 标签页后再点击导入。"));
  }
  let parsed;
  try {
    parsed = new URL(tab.url);
  } catch (e) {
    throw new SafeExtensionError(t("请先打开并切换到 https://gemini.google.com 标签页后再点击导入。"));
  }
  if (parsed.origin !== GEMINI_ORIGIN) {
    throw new SafeExtensionError(t("请先打开并切换到 https://gemini.google.com 标签页后再点击导入。"));
  }
  return tab;
}

function selectMatchingCookieStore(tab, stores) {
  if (!tab || typeof tab.id !== "number" || !Array.isArray(stores)) {
    throw new SafeExtensionError(
      t("无法确认当前活动标签页的 Cookie 存储区。请在已打开 Gemini 的同一窗口重试；无痕/InPrivate 窗口需先在扩展详情中开启「允许在无痕模式下运行」。")
    );
  }
  const store = stores.find(
    (s) => s && typeof s.id === "string" && s.id && Array.isArray(s.tabIds) && s.tabIds.includes(tab.id)
  );
  if (!store) {
    throw new SafeExtensionError(
      t("无法确认当前活动标签页的 Cookie 存储区。请在已打开 Gemini 的同一窗口重试；无痕/InPrivate 窗口需先在扩展详情中开启「允许在无痕模式下运行」。")
    );
  }
  return store;
}

async function ensureDestinationPermission(permissionOrigin) {
  if (!chrome.permissions || typeof chrome.permissions.request !== "function") {
    throw new SafeExtensionError(t("未获得目标服务地址的访问权限，已中止导入。"));
  }
  let granted = false;
  try {
    granted = await chrome.permissions.request({ origins: [permissionOrigin] });
  } catch (e) {
    throw new SafeExtensionError(t("未获得目标服务地址的访问权限，已中止导入。"));
  }
  if (granted !== true) {
    throw new SafeExtensionError(t("未获得目标服务地址的访问权限，已中止导入。"));
  }
}

function isValidCookieValue(val) {
  if (typeof val !== "string") return false;
  const cleaned = val.trim();
  if (!cleaned || cleaned.includes(";")) return false;
  return !/[\s\u0000-\u001f\u007f]/.test(cleaned);
}

async function grabCookies(activeTab) {
  const tab = verifyActiveGeminiTab(activeTab);
  const stores = await chrome.cookies.getAllCookieStores();
  const store = selectMatchingCookieStore(tab, stores);
  const windowKind = t(tab.incognito ? "无痕/InPrivate" : "普通");

  showLog(t("正在读取当前{window}窗口的 Gemini 会话 Cookie…", { window: windowKind }), "");

  const cookies = Object.create(null);

  for (const cookieName of ALLOWED_COOKIES) {
    const cookie = await chrome.cookies.get({
      url: GEMINI_COOKIE_URL,
      name: cookieName,
      storeId: store.id,
    });
    if (!cookie || (cookie.name && cookie.name !== cookieName) || typeof cookie.value !== "string") {
      continue;
    }
    const val = cookie.value.trim();
    if (!val) {
      continue;
    }
    if (!isValidCookieValue(val)) {
      throw new SafeExtensionError(t("读取到的 Cookie 值格式无效，已中止导入。"));
    }
    cookies[cookieName] = val;
  }

  for (const reqName of REQUIRED_COOKIES) {
    if (!Object.prototype.hasOwnProperty.call(cookies, reqName) || !cookies[reqName]) {
      throw new SafeExtensionError(
        t("未在当前窗口的 Cookie 存储区中读到 __Secure-1PSID。\n请确认您已在当前浏览器窗口登录 https://gemini.google.com。")
      );
    }
  }

  return { cookies, windowKind, storeId: store.id };
}

function mapServerError(statusCode) {
  if (statusCode === 401) {
    return t("配对令牌无效、已过期或已使用。\n请返回 Gemini Hub 管理后台重新生成一次性配对令牌。");
  }
  if (statusCode === 400) {
    return t("提交的 Cookie 格式不符合要求（仅接受 __Secure-1PSID 与可选 __Secure-1PSIDTS）。");
  }
  if (statusCode === 403) {
    return t("请求被服务端拒绝（HTTP 403）。");
  }
  if (statusCode === 404) {
    return t("未找到导入接口或绑定账号不存在（HTTP 404）。");
  }
  if (statusCode === 429) {
    return t("请求过于频繁（HTTP 429），请稍后重试。");
  }
  return t("导入失败（HTTP {status}），请检查服务状态后重试。", { status: statusCode });
}

async function uploadImportedCookies({ baseUrl, token, label, cookies }) {
  const payload = { cookies };
  if (label) {
    payload.label = label;
  }

  let res;
  try {
    res = await fetch(`${baseUrl}/api/extension/import`, {
      method: "POST",
      credentials: "omit",
      redirect: "error",
      cache: "no-store",
      referrerPolicy: "no-referrer",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${token}`,
      },
      body: JSON.stringify(payload),
    });
  } catch (e) {
    throw new SafeExtensionError(t("网络或权限请求失败，请检查服务地址、HTTPS 证书或连通性。"));
  }

  if (res.redirected || (res.status >= 300 && res.status < 400)) {
    throw new SafeExtensionError(t("服务端发生重定向，出于安全原因已拒绝本次上传。"));
  }

  if (!res.ok) {
    throw new SafeExtensionError(mapServerError(res.status));
  }

  let data = null;
  try {
    data = await res.json();
  } catch (e) {
    throw new SafeExtensionError(
      t("服务端返回了无效响应，未能确认导入结果，请确认服务地址是否为 Gemini Hub。")
    );
  }

  const validMode = data && (data.mode === "created_disabled" || data.mode === "refreshed");
  const acc = data && typeof data.account === "object" && data.account ? data.account : null;
  const hasValidAccount =
    acc &&
    typeof acc.id === "string" &&
    acc.id.trim().length > 0 &&
    typeof acc.label === "string" &&
    acc.label.trim().length > 0 &&
    typeof acc.enabled === "boolean" &&
    typeof acc.status === "string" &&
    acc.status.trim().length > 0;

  if (!data || data.imported !== true || !validMode || !hasValidAccount) {
    throw new SafeExtensionError(
      t("服务端返回了无效响应，未能确认导入结果，请确认服务地址是否为 Gemini Hub。")
    );
  }

  return {
    mode: data.mode,
    accountId: acc.id.trim(),
    accountLabel: acc.label.trim(),
    accountEnabled: acc.enabled,
    accountStatus: acc.status.trim(),
  };
}

async function loadCfg() {
  try {
    if (!chrome.storage || !chrome.storage.local) return;
    const obj = await chrome.storage.local.get(STORE);
    const cfg = obj && obj[STORE] ? obj[STORE] : {};
    if (typeof cfg.base === "string" && cfg.base.trim()) {
      const valid = validateDestination(cfg.base);
      if ($("base")) $("base").value = valid.baseUrl;
    }
  } catch (e) { /* ignore invalid or unavailable saved destination */ }
}

async function saveBaseOnly(baseUrl) {
  if (!chrome.storage || !chrome.storage.local) return;
  await chrome.storage.local.set({ [STORE]: { base: baseUrl } });
}

async function run() {
  const goBtn = $("go");
  if (goBtn) goBtn.disabled = true;

  try {
    const dest = validateDestination($("base") ? $("base").value : "");
    const token = ($("token") ? $("token").value : "").trim();
    const label = ($("label") ? $("label").value : "").trim().slice(0, 120);

    if (!token) {
      throw new SafeExtensionError(t("请先填写一次性配对令牌。"));
    }

    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    const activeTab = verifyActiveGeminiTab(Array.isArray(tabs) ? tabs[0] : null);

    await ensureDestinationPermission(dest.permissionOrigin);

    const { cookies, windowKind } = await grabCookies(activeTab);

    showLog(t("正在上传到 {base} …", { base: dest.baseUrl }), "");
    const result = await uploadImportedCookies({
      baseUrl: dest.baseUrl,
      token,
      label,
      cookies,
    });

    if ($("token")) $("token").value = "";
    await saveBaseOnly(dest.baseUrl);

    const hasPsidts = Object.prototype.hasOwnProperty.call(cookies, "__Secure-1PSIDTS");
    const cookieDesc = `__Secure-1PSID (${t(hasPsidts ? "包含" : "不含")} __Secure-1PSIDTS)`;
    const modeText =
      result.mode === "refreshed"
        ? t("已刷新现有账号 Cookie（原有配置已保留）")
        : t("新建已禁用账号（需探测后手动启用）");

    showLog(
      t(
        "✓ 已保存（未验证）\n账号：{label} ({id})\n模式：{mode}\n凭据：{cookies}\nCookie 来源：当前{window}窗口\n\n重要提示：导入成功仅代表 Cookie 已加密保存，不代表账号已通过验证。\n请前往 Gemini Hub 管理后台「账号池管理」执行「探测」，确认可用后手动启用账号。",
        {
          label: result.accountLabel,
          id: result.accountId,
          mode: modeText,
          cookies: cookieDesc,
          window: windowKind,
        }
      ),
      "ok"
    );
  } catch (err) {
    const safeMsg =
      err && err.isSafeExtensionError
        ? err.message
        : t("网络或权限请求失败，请检查服务地址、HTTPS 证书或连通性。");
    showLog(safeMsg, "bad");
  } finally {
    if (goBtn) goBtn.disabled = false;
  }
}

function initPopup() {
  applyLang();
  const langSel = $("langSel");
  if (langSel) {
    langSel.addEventListener("change", (e) => setLang(e.target.value));
  }
  const goBtn = $("go");
  if (goBtn) {
    goBtn.addEventListener("click", run);
  }
  loadCfg();
}

if (typeof document !== "undefined" && $("go")) {
  initPopup();
}
