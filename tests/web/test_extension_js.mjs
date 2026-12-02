import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const EXT_DIR = new URL("../../extension/", import.meta.url);
const POPUP_SRC = fs.readFileSync(new URL("popup.js", EXT_DIR), "utf8");
const POPUP_HTML = fs.readFileSync(new URL("popup.html", EXT_DIR), "utf8");
const MANIFEST = JSON.parse(fs.readFileSync(new URL("manifest.json", EXT_DIR), "utf8"));
const plain = (v) => JSON.parse(JSON.stringify(v));

function createPopupFixture({
  base = "https://hub.example.com",
  token = "ghub_pair_synthetic_token_001",
  label = "合成账号",
  activeTab = { id: 27, url: "https://gemini.google.com/app", incognito: false },
  stores = null,
  cookies = null,
  permissionGranted = true,
  fetchImpl = null,
  language = "zh-CN",
} = {}) {
  const calls = {
    permissionRequests: [],
    cookieStoreQueries: [],
    cookieGets: [],
    cookieGetAllCalled: false,
    uploads: [],
    storageSets: [],
    localStorageSets: [],
  };

  const elements = new Map();
  const makeEl = (id) => {
    const classSet = new Set();
    return {
      id,
      value: "",
      disabled: false,
      textContent: "",
      placeholder: "",
      listeners: {},
      classList: {
        add: (...names) => names.forEach((n) => classSet.add(n)),
        remove: (...names) => names.forEach((n) => classSet.delete(n)),
        toggle: (name, force) => {
          if (force === undefined) {
            if (classSet.has(name)) classSet.delete(name);
            else classSet.add(name);
          } else if (force) classSet.add(name);
          else classSet.delete(name);
        },
        contains: (name) => classSet.has(name),
      },
      className: "",
      addEventListener(evt, fn) {
        this.listeners[evt] = fn;
      },
    };
  };

  const el = (id) => {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  };

  el("base").value = base;
  el("token").value = token;
  el("label").value = label;

  const storeId = activeTab && activeTab.incognito ? "incognito-store-9" : "regular-store-3";
  const defaultStores = [
    { id: "other-store-1", tabIds: [11, 12] },
    { id: storeId, tabIds: activeTab ? [activeTab.id] : [999] },
  ];
  const defaultCookies = [
    { name: "__Secure-1PSID", value: "SYNTHETIC_1PSID_VALUE==", domain: ".google.com", path: "/", httpOnly: true },
    { name: "__Secure-1PSIDTS", value: "SYNTHETIC_1PSIDTS_VALUE", domain: ".google.com", path: "/", httpOnly: true },
    { name: "SID", value: "SYNTHETIC_NON_WHITELIST_SID", domain: ".google.com", path: "/", httpOnly: true },
    { name: "NID", value: "SYNTHETIC_NON_WHITELIST_NID", domain: ".google.com", path: "/", httpOnly: false },
  ];

  const context = vm.createContext({
    URL,
    document: {
      getElementById: el,
      querySelectorAll: () => [],
      documentElement: {},
      title: "Gemini Hub Cookie 导入",
    },
    navigator: { language },
    localStorage: {
      getItem: () => null,
      setItem: (k, v) => calls.localStorageSets.push({ k, v }),
    },
    location: { reload() {} },
    chrome: {
      storage: {
        local: {
          get: async () => ({}),
          set: async (obj) => {
            calls.storageSets.push(obj);
          },
        },
      },
      tabs: {
        query: async () => (activeTab ? [activeTab] : []),
      },
      permissions: {
        request: async (opts) => {
          calls.permissionRequests.push(opts);
          return permissionGranted;
        },
      },
      cookies: {
        getAllCookieStores: async () => {
          calls.cookieStoreQueries.push(true);
          return stores ?? defaultStores;
        },
        getAll: async () => {
          calls.cookieGetAllCalled = true;
          throw new Error("chrome.cookies.getAll must not be used");
        },
        get: async (query) => {
          calls.cookieGets.push(query);
          const list = cookies ?? defaultCookies;
          return list.find((c) => c.name === query.name) || null;
        },
      },
    },
    fetch:
      fetchImpl ||
      (async (url, init) => {
        calls.uploads.push({ url, init, body: JSON.parse(init.body) });
        return new Response(
          JSON.stringify({
            imported: true,
            mode: "created_disabled",
            account: { id: "acc_syn_1", label: label || "浏览器导入", enabled: false, status: "disabled" },
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }),
  });

  vm.runInContext(POPUP_SRC, context);
  return {
    calls,
    el,
    run: (expr) => vm.runInContext(expr, context),
  };
}

test("MV3 manifest enforces minimal permissions and popup has no inline scripts/styles", () => {
  assert.equal(MANIFEST.manifest_version, 3);
  assert.equal(MANIFEST.default_locale, "zh_CN");
  assert.deepEqual(MANIFEST.host_permissions, ["https://gemini.google.com/*"]);
  assert.ok(!MANIFEST.host_permissions.includes("http://*/*"));
  assert.ok(!MANIFEST.host_permissions.includes("https://*/*"));
  assert.deepEqual(MANIFEST.optional_host_permissions, [
    "https://*/*",
    "http://127.0.0.1/*",
    "http://localhost/*",
    "http://[::1]/*",
  ]);
  assert.equal(MANIFEST.background, undefined);
  assert.equal(MANIFEST.content_scripts, undefined);

  assert.match(POPUP_HTML, new RegExp(`id="extensionVersion"[^>]*>v${MANIFEST.version}<`));
  assert.ok(!/\bon[a-z]+\s*=/i.test(POPUP_HTML));
  assert.ok(!/\bstyle\s*=/i.test(POPUP_HTML));
  assert.ok(!POPUP_SRC.includes("innerHTML"));
  assert.ok(!/console\.(log|info|warn|error|debug)\s*\(/.test(POPUP_SRC));
});

test("Destination validation accepts HTTPS & loopback HTTP and rejects unsafe URLs", () => {
  const f = createPopupFixture();
  for (const [input, expectedBase, expectedPerm] of [
    ["https://hub.example.com", "https://hub.example.com", "https://hub.example.com/*"],
    ["https://hub.example.com/", "https://hub.example.com", "https://hub.example.com/*"],
    ["https://hub.example.com:8443/", "https://hub.example.com:8443", "https://hub.example.com/*"],
    ["http://127.0.0.1:18620", "http://127.0.0.1:18620", "http://127.0.0.1/*"],
    ["http://localhost:18620/", "http://localhost:18620", "http://localhost/*"],
    ["http://[::1]:18620", "http://[::1]:18620", "http://[::1]/*"],
  ]) {
    const res = f.run(`validateDestination(${JSON.stringify(input)})`);
    assert.equal(res.baseUrl, expectedBase);
    assert.equal(res.permissionOrigin, expectedPerm);
  }

  for (const bad of [
    "",
    "hub.example.com",
    "http://hub.example.com",
    "http://192.168.1.10:18620",
    "http://127.0.0.1.evil.com",
    "ftp://hub.example.com",
    "javascript:alert(1)",
    "https://user:pass@hub.example.com",
    "https://user@hub.example.com",
    "https://@hub.example.com",
    "https://hub.example.com?foo=bar",
    "https://hub.example.com?",
    "https://hub.example.com#frag",
    "https://hub.example.com#",
    "https://hub.example.com/admin",
  ]) {
    assert.throws(
      () => f.run(`validateDestination(${JSON.stringify(bad)})`),
      (err) => err && err.isSafeExtensionError === true,
      `Expected destination rejection for: ${bad}`
    );
  }
});

test("Wrong active tab or denied permission fails closed before cookie access", async () => {
  for (const badTab of [
    null,
    { id: 1, url: "http://gemini.google.com/app", incognito: false },
    { id: 1, url: "https://gemini.google.com.evil.com/app", incognito: false },
    { id: 1, url: "https://accounts.google.com/", incognito: false },
    { id: 1, url: "chrome://extensions", incognito: false },
  ]) {
    const f = createPopupFixture({ activeTab: badTab });
    await f.run("run()");
    assert.equal(f.calls.permissionRequests.length, 0);
    assert.equal(f.calls.cookieGets.length, 0);
    assert.equal(f.calls.cookieGetAllCalled, false);
    assert.equal(f.calls.uploads.length, 0);
    assert.match(f.el("log").textContent, /gemini\.google\.com/);
    assert.equal(f.el("go").disabled, false);
  }

  const denied = createPopupFixture({
    base: "http://127.0.0.1:18620",
    permissionGranted: false,
  });
  await denied.run("run()");
  assert.deepEqual(plain(denied.calls.permissionRequests), [{ origins: ["http://127.0.0.1/*"] }]);
  assert.equal(denied.calls.cookieStoreQueries.length, 0);
  assert.equal(denied.calls.cookieGets.length, 0);
  assert.equal(denied.calls.cookieGetAllCalled, false);
  assert.equal(denied.calls.uploads.length, 0);
  assert.match(denied.el("log").textContent, /访问权限/);
});

test("Cookie store lookup isolates regular vs incognito, uses two named cookies.get calls, and fails closed", async () => {
  for (const incognito of [false, true]) {
    const f = createPopupFixture({ activeTab: { id: 27, url: "https://gemini.google.com/app", incognito } });
    await f.run("run()");
    const expectedStore = incognito ? "incognito-store-9" : "regular-store-3";
    assert.equal(f.calls.cookieGetAllCalled, false);
    assert.deepEqual(plain(f.calls.cookieGets), [
      { url: "https://gemini.google.com/", name: "__Secure-1PSID", storeId: expectedStore },
      { url: "https://gemini.google.com/", name: "__Secure-1PSIDTS", storeId: expectedStore },
    ]);
    assert.equal(f.calls.uploads.length, 1);
    assert.deepEqual(plain(f.calls.uploads[0].body), {
      cookies: {
        "__Secure-1PSID": "SYNTHETIC_1PSID_VALUE==",
        "__Secure-1PSIDTS": "SYNTHETIC_1PSIDTS_VALUE",
      },
      label: "合成账号",
    });
    assert.equal(f.calls.uploads[0].body.cookies.SID, undefined);
    assert.equal(f.calls.uploads[0].body.cookies.NID, undefined);
    assert.match(
      f.el("log").textContent,
      incognito ? /Cookie 来源：当前无痕\/InPrivate窗口/ : /Cookie 来源：当前普通窗口/
    );
    assert.match(f.el("log").textContent, /导入成功仅代表 Cookie 已加密保存，不代表账号已通过验证/);
    assert.match(f.el("log").textContent, /探测.*手动启用/);
  }

  // IPv6 loopback destination matches optional_host_permissions http://[::1]/*
  const ipv6 = createPopupFixture({ base: "http://[::1]:18620" });
  await ipv6.run("run()");
  assert.deepEqual(plain(ipv6.calls.permissionRequests), [{ origins: ["http://[::1]/*"] }]);
  assert.equal(ipv6.calls.uploads[0].url, "http://[::1]:18620/api/extension/import");

  // Missing matching cookie store fails closed
  const missingStore = createPopupFixture({ stores: [{ id: "wrong-store", tabIds: [99] }] });
  await missingStore.run("run()");
  assert.equal(missingStore.calls.cookieGets.length, 0);
  assert.equal(missingStore.calls.uploads.length, 0);
  assert.match(missingStore.el("log").textContent, /Cookie 存储区/);

  // Missing required __Secure-1PSID fails closed; optional __Secure-1PSIDTS omitted still succeeds
  const missingPsid = createPopupFixture({
    cookies: [{ name: "__Secure-1PSIDTS", value: "SYNTHETIC_TS_ONLY" }],
  });
  await missingPsid.run("run()");
  assert.equal(missingPsid.calls.uploads.length, 0);
  assert.match(missingPsid.el("log").textContent, /__Secure-1PSID/);

  const psidOnly = createPopupFixture({
    cookies: [
      { name: "__Secure-1PSID", value: "FIRST_PATH_PRIORITY", domain: ".google.com", path: "/app", secure: true, httpOnly: true },
      { name: "SID", value: "SHOULD_NEVER_BE_QUERIED" },
    ],
  });
  await psidOnly.run("run()");
  assert.equal(psidOnly.calls.uploads.length, 1);
  assert.deepEqual(plain(psidOnly.calls.uploads[0].body.cookies), {
    "__Secure-1PSID": "FIRST_PATH_PRIORITY",
  });
});

test("Upload omits browser credentials, rejects redirects, suppresses raw server echoes, and never persists secrets", async () => {
  const f = createPopupFixture({
    base: "https://hub.example.com:8443/",
    token: "ghub_pair_synthetic_secret_999",
  });
  await f.run("run()");

  assert.equal(f.calls.permissionRequests.length, 1);
  assert.deepEqual(plain(f.calls.permissionRequests[0]), { origins: ["https://hub.example.com/*"] });
  assert.equal(f.calls.uploads[0].url, "https://hub.example.com:8443/api/extension/import");
  assert.equal(f.calls.uploads[0].init.method, "POST");
  assert.equal(f.calls.uploads[0].init.credentials, "omit");
  assert.equal(f.calls.uploads[0].init.redirect, "error");
  assert.equal(f.calls.uploads[0].init.headers.Authorization, "Bearer ghub_pair_synthetic_secret_999");

  // Token cleared from DOM and NEVER persisted to chrome.storage.local or localStorage
  assert.equal(f.el("token").value, "");
  assert.deepEqual(plain(f.calls.storageSets), [{ gemini_hub_ext_cfg: { base: "https://hub.example.com:8443" } }]);
  assert.equal(f.calls.localStorageSets.length, 0);

  // Redirect response rejected
  const redirected = createPopupFixture({
    fetchImpl: async () => ({ status: 200, ok: true, redirected: true, json: async () => ({}) }),
  });
  await redirected.run("run()");
  assert.match(redirected.el("log").textContent, /重定向/);

  // Server error body never echoed verbatim
  const leakyServer = createPopupFixture({
    fetchImpl: async () =>
      new Response(JSON.stringify({ detail: "LEAKY_SERVER_DETAIL_MUST_NOT_SHOW" }), {
        status: 401,
        headers: { "content-type": "application/json" },
      }),
  });
  await leakyServer.run("run()");
  assert.ok(!leakyServer.el("log").textContent.includes("LEAKY_SERVER_DETAIL_MUST_NOT_SHOW"));
  assert.match(leakyServer.el("log").textContent, /配对令牌无效/);

  // HTTP 200 non-confirming responses (HTML, error JSON, false imported, unsupported mode, missing account fields) must fail closed
  for (const [desc, bodyText, ctype] of [
    ["200 HTML portal", "<html><body>CAPTIVE_PORTAL_MUST_NOT_SHOW</body></html>", "text/html"],
    ["200 empty body", "", "text/plain"],
    ["200 error JSON", JSON.stringify({ error: { message: "RAW_ERROR_JSON_LEAK" } }), "application/json"],
    ["200 imported=false", JSON.stringify({ imported: false, mode: "created_disabled", account: { id: "a1", label: "L", enabled: false, status: "disabled" } }), "application/json"],
    ["200 unsupported mode", JSON.stringify({ imported: true, mode: "unexpected", account: { id: "a1", label: "L", enabled: false, status: "disabled" } }), "application/json"],
    ["200 missing account.id", JSON.stringify({ imported: true, mode: "created_disabled", account: { id: "", label: "L", enabled: false, status: "disabled" } }), "application/json"],
    ["200 missing account.enabled", JSON.stringify({ imported: true, mode: "created_disabled", account: { id: "a1", label: "L", status: "disabled" } }), "application/json"],
  ]) {
    const bad200 = createPopupFixture({
      token: "ghub_pair_keep_on_invalid_200",
      fetchImpl: async () =>
        new Response(bodyText, {
          status: 200,
          headers: { "content-type": ctype },
        }),
    });
    await bad200.run("run()");
    assert.match(bad200.el("log").textContent, /无效响应/, desc);
    assert.ok(!bad200.el("log").textContent.includes("CAPTIVE_PORTAL_MUST_NOT_SHOW"), desc);
    assert.ok(!bad200.el("log").textContent.includes("RAW_ERROR_JSON_LEAK"), desc);
    assert.equal(bad200.el("token").value, "ghub_pair_keep_on_invalid_200", `${desc}: must keep token on failed confirmation`);
    assert.equal(bad200.calls.storageSets.length, 0, `${desc}: must not save destination on failed confirmation`);
  }
});
