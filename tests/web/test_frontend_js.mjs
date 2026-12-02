import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

import { createApiClient, ApiError, extractErrorMessage, parseRetryAfter } from "../../web/assets/api.js";
import { createSseParser, consumeSseStream } from "../../web/assets/sse.js";
import { isSafeHref, escapeHtml, createMarkdownRenderer } from "../../web/assets/markdown.js";
import { createChatController } from "../../web/assets/chat.js";
import { createAdminController } from "../../web/assets/admin.js";
import { bootstrapApp } from "../../web/assets/app.js";

const require = createRequire(import.meta.url);
const markedLib = require("../../web/vendor/marked/marked.umd.js");

test("SSE parser handles chunk splits, CRLF/LF/CR, UTF-8 multi-byte splits, and all UI events", async () => {
  const events = [];
  const parser = createSseParser((evt) => events.push(evt));

  const chunks = [
    ": keepalive\r",
    "\nevent: meta\r\n",
    'data: {"conversation_id":"c1","account_id":"acc_1"}\r\n\r',
    "\nevent: thought\n",
    'data: {"delta":"先分析',
    '问题"}\n\n',
    "event: delta\n",
    "data: {\"delta\":\"第一行\n\n",
    "event: delta\n",
    'data: {"delta":"第二',
    '行"}\n\n',
    'event: done\ndata: {"message":{"id":"m1"},"account_id":"acc_1"}\n',
    "\n",
    "event: cancelled\ndata: {\"partial_content\":\"部分\"}\n\n",
    "event: error\ndata: {\"code\":\"rate_limited\",\"message\":\"冷却中\"}\n\n",
  ];

  for (const ch of chunks) {
    parser.feed(ch);
  }
  parser.flush();

  assert.equal(events[0].event, "meta");
  assert.equal(events[0].data.account_id, "acc_1");
  assert.equal(events[1].event, "thought");
  assert.equal(events[1].data.delta, "先分析问题");
  // Malformed JSON on invalid split data line does not throw; parseError recorded
  assert.equal(events[2].event, "delta");
  assert.ok(events[2].parseError);
  assert.equal(events[3].event, "delta");
  assert.equal(events[3].data.delta, "第二行");
  assert.equal(events[4].event, "done");
  assert.equal(events[4].data.message.id, "m1");
  assert.equal(events[5].event, "cancelled");
  assert.equal(events[5].data.partial_content, "部分");
  assert.equal(events[6].event, "error");
  assert.equal(events[6].data.code, "rate_limited");
});

test("consumeSseStream decodes split UTF-8 byte sequences across ReadableStream chunks", async () => {
  const text = 'event: delta\ndata: {"delta":"中文🚀测试"}\n\n';
  const fullBytes = new TextEncoder().encode(text);
  // Split right inside multi-byte UTF-8 sequences (every 2 bytes)
  const slices = [];
  for (let i = 0; i < fullBytes.length; i += 2) {
    slices.push(fullBytes.slice(i, i + 2));
  }
  let idx = 0;
  const fakeResponse = {
    body: new ReadableStream({
      pull(controller) {
        if (idx < slices.length) {
          controller.enqueue(slices[idx++]);
        } else {
          controller.close();
        }
      },
    }),
  };
  const received = [];
  await consumeSseStream(fakeResponse, (evt) => received.push(evt));
  assert.equal(received.length, 1);
  assert.equal(received[0].event, "delta");
  assert.equal(received[0].data.delta, "中文🚀测试");
});

test("API client sends X-CSRF-Token only on writes, handles Retry-After, and triggers 401 hook", async () => {
  const calls = [];
  let unauthorizedCount = 0;

  const fakeFetch = async (path, init) => {
    calls.push({ path, init });
    if (path === "/api/ok") {
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (path === "/api/limited") {
      return new Response(JSON.stringify({ error: { code: "rate_limited", message: "Locked" } }), {
        status: 429,
        headers: { "content-type": "application/json", "Retry-After": "42" },
      });
    }
    return new Response(JSON.stringify({ detail: "Expired" }), {
      status: 401,
      headers: { "content-type": "application/json" },
    });
  };

  const api = createApiClient({
    fetchImpl: fakeFetch,
    onUnauthorized: () => {
      unauthorizedCount += 1;
    },
  });
  api.setCsrfToken("csrf-secret-xyz");

  await api.get("/api/ok");
  assert.equal(calls[0].init.headers.get("X-CSRF-Token"), null);

  await api.post("/api/ok", { hello: "world" });
  assert.equal(calls[1].init.headers.get("X-CSRF-Token"), "csrf-secret-xyz");
  assert.equal(calls[1].init.headers.get("Content-Type"), "application/json");

  await assert.rejects(
    () => api.post("/api/limited", {}),
    (err) => err instanceof ApiError && err.status === 429 && err.retryAfter === 42 && err.code === "rate_limited"
  );

  await assert.rejects(
    () => api.get("/api/expired"),
    (err) => err instanceof ApiError && err.status === 401
  );
  assert.equal(unauthorizedCount, 1);

  assert.equal(parseRetryAfter("15"), 15);
  assert.deepEqual(extractErrorMessage({ detail: "Bad" }, 400), { message: "Bad", code: null });
});

test("isSafeHref restricts link protocols strictly to http, https, mailto, and #fragment", () => {
  assert.equal(isSafeHref("https://example.com/docs"), true);
  assert.equal(isSafeHref("http://localhost:8080/a"), true);
  assert.equal(isSafeHref("mailto:test@example.com"), true);
  assert.equal(isSafeHref("#heading-1"), true);

  for (const unsafe of [
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    "java\tscript:alert(1)",
    "java\nscript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
    "//evil.example.com/phish",
    "\\\\evil\\share",
    "/api/admin/accounts",
    "",
    null,
  ]) {
    assert.equal(isSafeHref(unsafe), false, `Expected unsafe href to be rejected: ${String(unsafe)}`);
  }
  assert.equal(escapeHtml('<script>"\'&'), "&lt;script&gt;&quot;&#39;&amp;");
});

test("Markdown renderer escapes raw HTML, passes strict DOMPurify options, and wraps code blocks", () => {
  const purifyCalls = [];
  const fakePurify = {
    sanitize(html, opts) {
      purifyCalls.push({ html, opts });
      return html;
    },
  };

  // Minimal mock DOM supporting createElement, querySelector, querySelectorAll, insertBefore, replaceWith
  function makeNode(tag, attrs = {}) {
    const node = {
      tagName: tag.toUpperCase(),
      attributes: { ...attrs },
      children: [],
      parentNode: null,
      textContent: "",
      _innerHTML: "",
      listeners: {},
      className: attrs.class || "",
      getAttribute(k) {
        return Object.hasOwn(this.attributes, k) ? this.attributes[k] : null;
      },
      setAttribute(k, v) {
        this.attributes[k] = String(v);
        if (k === "class") this.className = String(v);
      },
      append(...nodes) {
        for (const n of nodes) {
          n.parentNode = this;
          this.children.push(n);
        }
      },
      insertBefore(newNode, refNode) {
        const i = this.children.indexOf(refNode);
        newNode.parentNode = this;
        if (i === -1) this.children.push(newNode);
        else this.children.splice(i, 0, newNode);
      },
      replaceWith(other) {
        if (!this.parentNode) return;
        const i = this.parentNode.children.indexOf(this);
        other.parentNode = this.parentNode;
        if (i !== -1) this.parentNode.children[i] = other;
      },
      addEventListener(evt, fn) {
        this.listeners[evt] = fn;
      },
      querySelector(sel) {
        return this.querySelectorAll(sel)[0] || null;
      },
      querySelectorAll(sel) {
        const want = sel.toUpperCase();
        const out = [];
        const walk = (cur) => {
          for (const ch of cur.children) {
            if (ch.tagName === want) out.push(ch);
            walk(ch);
          }
        };
        walk(this);
        return out;
      },
    };
    return node;
  }

  const fakeDoc = {
    createElement: (tag) => makeNode(tag),
  };

  let copiedPayload = null;
  const renderer = createMarkdownRenderer({
    markedLib,
    purifyLib: fakePurify,
    doc: fakeDoc,
    onCopyCode: (text) => {
      copiedPayload = text;
    },
  });

  const md = [
    "# 标题",
    '<script>alert("xss")</script>',
    "[安全](https://example.com) [危险](javascript:alert(1))",
    "",
    "```python",
    "print('hello')",
    "```",
  ].join("\n");

  const sanitized = renderer.parseToSanitizedHtml(md);
  assert.ok(!sanitized.includes("<script>"));
  assert.ok(sanitized.includes("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;"));
  assert.equal(purifyCalls[0].opts.ALLOW_DATA_ATTR, false);
  assert.equal(purifyCalls[0].opts.ALLOW_ARIA_ATTR, false);
  assert.ok(purifyCalls[0].opts.FORBID_TAGS.includes("script"));
  assert.ok(purifyCalls[0].opts.FORBID_ATTR.includes("style"));
  assert.ok(purifyCalls[0].opts.ALLOWED_URI_REGEXP instanceof RegExp);

  // Test DOM post-sanitization & code block copy enhancement on mock DOM
  const container = makeNode("div");
  const badLink = makeNode("a", { href: "javascript:alert(1)" });
  badLink.textContent = "bad";
  const goodLink = makeNode("a", { href: "https://example.com" });
  goodLink.textContent = "good";
  const pre = makeNode("pre");
  const code = makeNode("code", { class: "language-python" });
  code.textContent = "print('hello')";
  pre.append(code);
  container.append(badLink, goodLink, pre);

  // Run renderInto using controlled fakePurify + pre-populated container hook test
  // Directly verify renderInto sets sanitized HTML and calls sanitizeLinksAndEnhance
  const simpleContainer = makeNode("div");
  let setHtmlValue = "";
  Object.defineProperty(simpleContainer, "innerHTML", {
    set(val) {
      setHtmlValue = val;
      simpleContainer.children = [];
      const a1 = makeNode("a", { href: "javascript:alert(1)" });
      a1.textContent = "bad";
      const a2 = makeNode("a", { href: "https://example.com" });
      a2.textContent = "good";
      const a3 = makeNode("a");
      a3.textContent = "stripped";
      const p1 = makeNode("pre");
      const c1 = makeNode("code", { class: "language-python" });
      c1.textContent = "print('hello')";
      p1.append(c1);
      simpleContainer.append(a1, a2, a3, p1);
    },
    get() {
      return setHtmlValue;
    },
  });

  renderer.renderInto(simpleContainer, md);
  assert.equal(simpleContainer.children[0].tagName, "SPAN");
  assert.equal(simpleContainer.children[0].className, "blocked-link");
  assert.equal(simpleContainer.children[0].textContent, "bad");
  assert.equal(simpleContainer.children[1].getAttribute("rel"), "noopener noreferrer nofollow");
  assert.equal(simpleContainer.children[1].getAttribute("target"), "_blank");
  assert.equal(simpleContainer.children[2].tagName, "SPAN");
  assert.equal(simpleContainer.children[2].className, "blocked-link");
  assert.equal(simpleContainer.children[2].textContent, "stripped");
  assert.equal(simpleContainer.children[3].className, "code-block");
  const header = simpleContainer.children[3].children[0];
  assert.equal(header.children[0].textContent, "python");
  header.children[1].listeners.click();
  assert.equal(copiedPayload, "print('hello')");
});

function createControllerMockDocument() {
  const byId = new Map();

  function makeEl(tag = "div", id = "") {
    let classSet = new Set();
    let textVal = "";
    const el = {
      tagName: tag.toUpperCase(),
      id,
      attributes: {},
      dataset: {},
      style: {},
      children: [],
      parentNode: null,
      listeners: {},
      value: "",
      checked: false,
      disabled: false,
      open: false,
      type: "text",
      scrollTop: 0,
      scrollHeight: 100,
      get className() {
        return Array.from(classSet).join(" ");
      },
      set className(val) {
        classSet = new Set(String(val || "").split(/\s+/).filter(Boolean));
      },
      classList: {
        add(...names) {
          for (const n of names) if (n) classSet.add(n);
        },
        remove(...names) {
          for (const n of names) classSet.delete(n);
        },
        toggle(name, force) {
          if (force === undefined) {
            if (classSet.has(name)) classSet.delete(name);
            else classSet.add(name);
          } else if (force) {
            classSet.add(name);
          } else {
            classSet.delete(name);
          }
        },
        contains(name) {
          return classSet.has(name);
        },
      },
      get textContent() {
        if (this.children.length > 0 && !textVal) {
          return this.children.map((c) => c.textContent).join("");
        }
        return textVal;
      },
      set textContent(val) {
        textVal = String(val ?? "");
        if (textVal === "") {
          this.children = [];
        }
      },
      getAttribute(k) {
        return Object.hasOwn(this.attributes, k) ? this.attributes[k] : null;
      },
      setAttribute(k, v) {
        this.attributes[k] = String(v);
        if (k === "class") this.className = String(v);
      },
      append(...nodes) {
        for (const n of nodes) {
          if (typeof n === "string") continue;
          n.parentNode = this;
          this.children.push(n);
        }
      },
      appendChild(n) {
        n.parentNode = this;
        this.children.push(n);
        return n;
      },
      remove() {
        if (!this.parentNode) return;
        const idx = this.parentNode.children.indexOf(this);
        if (idx !== -1) this.parentNode.children.splice(idx, 1);
        this.parentNode = null;
      },
      addEventListener(evt, fn) {
        this.listeners[evt] = this.listeners[evt] || [];
        this.listeners[evt].push(fn);
      },
      async trigger(evt, eventObj = { preventDefault() {}, stopPropagation() {} }) {
        for (const fn of this.listeners[evt] || []) {
          await fn(eventObj);
        }
      },
      focus() {},
      select() {},
      querySelector(sel) {
        return this.querySelectorAll(sel)[0] || null;
      },
      querySelectorAll(sel) {
        const out = [];
        const isClass = sel.startsWith(".");
        const want = isClass ? sel.slice(1) : sel.toUpperCase();
        const walk = (cur) => {
          for (const ch of cur.children) {
            if (isClass ? ch.classList.contains(want) : ch.tagName === want) {
              out.push(ch);
            }
            walk(ch);
          }
        };
        walk(this);
        return out;
      },
    };
    return el;
  }

  return {
    createElement: (tag) => makeEl(tag),
    getElementById(id) {
      if (!byId.has(id)) {
        const tag = id.includes("toggle") || id.includes("checkbox") ? "input" : "div";
        const el = makeEl(tag, id);
        if (id === "stream-toggle") el.checked = true;
        byId.set(id, el);
      }
      return byId.get(id);
    },
  };
}

function makeFakeMarkdown() {
  return {
    renderInto(container, text) {
      container.textContent = text;
    },
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test("UI01: delayed conversation selection cannot hijack active generation or route cancel to wrong conversation", async () => {
  const doc = createControllerMockDocument();
  const delayedGetB = deferred();
  const apiCalls = [];
  let streamController = null;

  const mockFetch = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    apiCalls.push({ method, url, signal: init.signal });

    if (url === "/api/admin/settings") {
      return new Response(JSON.stringify({ settings: {} }), { status: 200, headers: { "content-type": "application/json" } });
    }
    if (url === "/api/chats/models") {
      return new Response(JSON.stringify({ models: ["gemini-2.5-pro"], ready: true, reason: "ready" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url === "/api/admin/accounts") {
      return new Response(JSON.stringify({ accounts: [] }), { status: 200, headers: { "content-type": "application/json" } });
    }
    if (url === "/api/chats") {
      return new Response(
        JSON.stringify({
          conversations: [
            { id: "A", title: "会话A", model: "gemini-2.5-pro", pinned: false, message_count: 1, updated_at: 100 },
            { id: "B", title: "会话B", model: "gemini-2.5-pro", pinned: false, message_count: 1, updated_at: 90 },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/api/chats/A" && method === "GET") {
      return new Response(
        JSON.stringify({
          conversation: { id: "A", title: "会话A", model: "gemini-2.5-pro", pinned: false },
          messages: [{ id: "mA0", role: "user", content: "历史A", status: "completed", created_at: 100 }],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/api/chats/B" && method === "GET") {
      return delayedGetB.promise;
    }
    if (url === "/api/chats/A/messages" && method === "POST") {
      const body = new ReadableStream({
        start(ctrl) {
          streamController = ctrl;
          ctrl.enqueue(new TextEncoder().encode('event: meta\ndata: {"account_id":"acc_1"}\n\n'));
          ctrl.enqueue(new TextEncoder().encode('event: delta\ndata: {"delta":"A部分"}\n\n'));
        },
      });
      return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
    }
    if (url === "/api/chats/A/cancel" && method === "POST") {
      streamController.enqueue(new TextEncoder().encode('event: cancelled\ndata: {"partial_content":"A部分"}\n\n'));
      streamController.close();
      return new Response(JSON.stringify({ cancelled: true, conversation_id: "A" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    throw new Error(`Unexpected request: ${method} ${url}`);
  };

  const api = createApiClient({ fetchImpl: mockFetch });
  api.setCsrfToken("csrf-ui01");
  const ctrl = createChatController({
    api,
    markdown: makeFakeMarkdown(),
    toast: () => {},
    confirmDialog: async () => true,
    promptDialog: async () => null,
    doc,
    fetchImpl: mockFetch,
  });

  await ctrl.init();
  assert.equal(ctrl.getSnapshot().activeId, "A");

  // Click B (slow GET), then immediately send on A before B returns
  const pendingSelectB = ctrl.selectConversation("B");
  const sendPromise = ctrl.sendMessage("继续问A");

  // Wait a microtask so A stream starts and B is still pending
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(ctrl.getSnapshot().generating, true);
  assert.equal(ctrl.getSnapshot().activeGenerationId, "A");

  // Resolve delayed GET /api/chats/B while A is generating
  delayedGetB.resolve(
    new Response(
      JSON.stringify({
        conversation: { id: "B", title: "会话B", model: "gemini-2.5-pro", pinned: false },
        messages: [{ id: "mB0", role: "user", content: "历史B", status: "completed", created_at: 90 }],
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    )
  );
  await pendingSelectB;

  // Active conversation and messages MUST remain A
  const duringSnap = ctrl.getSnapshot();
  assert.equal(duringSnap.activeId, "A");
  assert.equal(duringSnap.messages[0].content, "历史A");
  assert.ok(duringSnap.messages.some((m) => m.content === "A部分"));

  // Cancel MUST target /api/chats/A/cancel, NOT /api/chats/B/cancel
  await ctrl.cancelActiveGeneration();
  await sendPromise;

  const cancelPosts = apiCalls.filter((c) => c.method === "POST" && c.url.endsWith("/cancel"));
  assert.equal(cancelPosts.length, 1);
  assert.equal(cancelPosts[0].url, "/api/chats/A/cancel");
  assert.equal(ctrl.getSnapshot().generating, false);
  assert.equal(ctrl.getSnapshot().activeId, "A");
});

test("UI01: rapid out-of-order conversation switches discard stale response and cancelled:false aborts stuck stream", async () => {
  const doc = createControllerMockDocument();
  const delayedGetB = deferred();
  let abortedSignalSeen = false;

  const mockFetch = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    if (url === "/api/admin/settings") return new Response(JSON.stringify({ settings: {} }), { status: 200, headers: { "content-type": "application/json" } });
    if (url === "/api/chats/models") return new Response(JSON.stringify({ models: ["gemini-2.5-pro"], ready: true, reason: "ready" }), { status: 200, headers: { "content-type": "application/json" } });
    if (url === "/api/admin/accounts") return new Response(JSON.stringify({ accounts: [] }), { status: 200, headers: { "content-type": "application/json" } });
    if (url === "/api/chats") {
      return new Response(
        JSON.stringify({
          conversations: [
            { id: "B", title: "会话B", pinned: false, message_count: 1, updated_at: 90 },
            { id: "C", title: "会话C", pinned: false, message_count: 1, updated_at: 80 },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/api/chats/B" && method === "GET") return delayedGetB.promise;
    if (url === "/api/chats/C" && method === "GET") {
      return new Response(
        JSON.stringify({
          conversation: { id: "C", title: "会话C", pinned: false },
          messages: [{ id: "mC", role: "user", content: "来自C", status: "completed" }],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/api/chats/C/messages" && method === "POST") {
      const body = new ReadableStream({
        start(ctrl) {
          ctrl.enqueue(new TextEncoder().encode('event: delta\ndata: {"delta":"进行中"}\n\n'));
          init.signal.addEventListener("abort", () => {
            abortedSignalSeen = true;
            try {
              ctrl.error(Object.assign(new Error("Aborted"), { name: "AbortError" }));
            } catch {
              // ignore
            }
          });
        },
      });
      return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
    }
    if (url === "/api/chats/C/cancel" && method === "POST") {
      return new Response(JSON.stringify({ cancelled: false, conversation_id: "C" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    throw new Error(`Unexpected ${method} ${url}`);
  };

  const api = createApiClient({ fetchImpl: mockFetch });
  api.setCsrfToken("csrf-ui01b");
  const ctrl = createChatController({
    api,
    markdown: makeFakeMarkdown(),
    toast: () => {},
    confirmDialog: async () => true,
    promptDialog: async () => null,
    doc,
    fetchImpl: mockFetch,
  });

  await ctrl.refreshModelsAndPool();
  // Click B (slow) then C (fast)
  const pB = ctrl.selectConversation("B");
  const pC = ctrl.selectConversation("C");
  await pC;
  assert.equal(ctrl.getSnapshot().activeId, "C");

  // Stale B resolves later; MUST NOT overwrite C
  delayedGetB.resolve(
    new Response(
      JSON.stringify({
        conversation: { id: "B", title: "会话B", pinned: false },
        messages: [{ id: "mB", role: "user", content: "来自B", status: "completed" }],
      }),
      { status: 200, headers: { "content-type": "application/json" } }
    )
  );
  await pB;
  assert.equal(ctrl.getSnapshot().activeId, "C");
  assert.equal(ctrl.getSnapshot().messages[0].content, "来自C");

  // Start stream on C, then /cancel returns cancelled: false -> must immediately abort stream and unstick UI
  const sendP = ctrl.sendMessage("测试cancelled false");
  await new Promise((r) => setTimeout(r, 15));
  await ctrl.cancelActiveGeneration();
  await sendP;

  assert.equal(abortedSignalSeen, true);
  assert.equal(ctrl.getSnapshot().generating, false);
  const lastMsg = ctrl.getSnapshot().messages.at(-1);
  assert.equal(lastMsg.content, "进行中");
  assert.equal(lastMsg.status, "error");
  assert.match(lastMsg.error_message, /cancelled: false/);
});

test("UI02: SSE EOF without terminal event marks interrupted error and preserves partial content/thoughts across all variants", async () => {
  for (const scenario of [
    {
      name: "partial delta then EOF",
      frames: ['event: delta\ndata: {"delta":"partial only"}\n\n'],
      expectContent: "partial only",
      expectThoughts: "",
    },
    {
      name: "thought only then EOF",
      frames: ['event: thought\ndata: {"delta":"思考到一半"}\n\n'],
      expectContent: "",
      expectThoughts: "思考到一半",
    },
    {
      name: "empty stream immediate EOF",
      frames: [],
      expectContent: "",
      expectThoughts: "",
    },
    {
      name: "malformed done payload then EOF",
      frames: ['event: delta\ndata: {"delta":"半截"}\n\nevent: done\ndata: {broken_json\n\n'],
      expectContent: "半截",
      expectThoughts: "",
    },
  ]) {
    const doc = createControllerMockDocument();
    const mockFetch = async (url, init = {}) => {
      const method = (init.method || "GET").toUpperCase();
      if (url === "/api/admin/settings") return new Response(JSON.stringify({ settings: {} }), { status: 200, headers: { "content-type": "application/json" } });
      if (url === "/api/chats/models") return new Response(JSON.stringify({ models: ["gemini-2.5-pro"], ready: true, reason: "ready" }), { status: 200, headers: { "content-type": "application/json" } });
      if (url === "/api/admin/accounts") return new Response(JSON.stringify({ accounts: [] }), { status: 200, headers: { "content-type": "application/json" } });
      if (url === "/api/chats") {
        return new Response(
          JSON.stringify({ conversations: [{ id: "A", title: "会话A", pinned: false, message_count: 0, updated_at: 1 }] }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url === "/api/chats/A" && method === "GET") {
        return new Response(
          JSON.stringify({ conversation: { id: "A", title: "会话A", pinned: false }, messages: [] }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url === "/api/chats/A/messages" && method === "POST") {
        const body = new ReadableStream({
          start(ctrl) {
            for (const f of scenario.frames) {
              ctrl.enqueue(new TextEncoder().encode(f));
            }
            ctrl.close();
          },
        });
        return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
      }
      throw new Error(`Unexpected ${method} ${url}`);
    };

    const api = createApiClient({ fetchImpl: mockFetch });
    api.setCsrfToken("csrf-ui02");
    const ctrl = createChatController({
      api,
      markdown: makeFakeMarkdown(),
      toast: () => {},
      confirmDialog: async () => true,
      promptDialog: async () => null,
      doc,
      fetchImpl: mockFetch,
    });

    await ctrl.init();
    await ctrl.sendMessage("请回答");

    const snap = ctrl.getSnapshot();
    const asst = snap.messages.at(-1);
    assert.equal(asst.status, "error", `${scenario.name}: must NOT be completed`);
    assert.equal(asst.content, scenario.expectContent, `${scenario.name}: preserve content`);
    assert.equal(asst.thoughts, scenario.expectThoughts, `${scenario.name}: preserve thoughts`);
    assert.ok(asst.error_message && asst.error_message.includes("中断"), `${scenario.name}: must explain interruption`);
    assert.equal(doc.getElementById("chat-error-banner").classList.contains("is-hidden"), false, `${scenario.name}: banner visible`);
  }
});

test("UI03: logout network failure hides workspace without claiming safe logout and allows CSRF-authenticated retry", async () => {
  const doc = createControllerMockDocument();
  const win = { location: { hash: "#/chat" } };
  let logoutAttempts = 0;
  let networkDown = true;
  let lastLogoutCsrf = null;
  let chatResetCalls = 0;
  let adminResetCalls = 0;

  const mockFetch = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    if (url === "/api/info") {
      return new Response(JSON.stringify({ version: "0.1.0", capabilities: { streaming: true, attachments: false, image_generation: false } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url === "/health") {
      return new Response(JSON.stringify({ status: "ok", ready: false, pool: { ready: false, reason: "no_enabled_accounts" } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url === "/api/auth/status") {
      return new Response(JSON.stringify({ initialized: true, authenticated: true, csrf_token: "csrf-live-999" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url === "/api/auth/logout" && method === "POST") {
      logoutAttempts += 1;
      lastLogoutCsrf = new Headers(init.headers).get("X-CSRF-Token");
      if (networkDown === true) {
        throw new TypeError("Failed to fetch");
      }
      if (networkDown === "401") {
        return new Response(JSON.stringify({ detail: "Session expired" }), {
          status: 401,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ authenticated: false }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    throw new Error(`Unexpected ${method} ${url}`);
  };

  const app = bootstrapApp({
    doc,
    win,
    fetchImpl: mockFetch,
    markdownRenderer: makeFakeMarkdown(),
    chatControllerFactory: () => ({
      init: async () => {},
      applyCapabilities: () => {},
      refreshModelsAndPool: async () => {},
      refreshAccountLabels: async () => {},
      loadConversations: async () => {},
      reset: () => {
        chatResetCalls += 1;
      },
    }),
    adminControllerFactory: () => ({
      switchTab: async () => {},
      loadActiveTab: async () => {},
      setServiceInfo: () => {},
      reset: () => {
        adminResetCalls += 1;
      },
    }),
    autoStart: false,
  });

  await app.start();
  assert.equal(doc.getElementById("workspace").classList.contains("is-hidden"), false);

  // Attempt logout while offline -> MUST NOT claim safe logout, MUST show retry button, MUST retain CSRF token for retry
  const firstResult = await app.performLogout();
  assert.equal(firstResult, false);
  assert.equal(logoutAttempts, 1);
  assert.equal(chatResetCalls, 1);
  assert.equal(adminResetCalls, 1);
  assert.equal(doc.getElementById("workspace").classList.contains("is-hidden"), true);
  assert.equal(doc.getElementById("auth-shell").classList.contains("is-hidden"), false);
  assert.equal(doc.getElementById("retry-logout-btn").classList.contains("is-hidden"), false);

  const alertEl = doc.getElementById("auth-alert");
  assert.ok(!alertEl.textContent.includes("安全退出"), "Must NOT claim safe logout on network error");
  assert.match(alertEl.textContent, /未能确认/);
  assert.equal(app.api.getCsrfToken(), "csrf-live-999");

  // Network recovers; click retry button -> sends X-CSRF-Token, revokes session, clears token, shows confirmed message
  networkDown = false;
  await doc.getElementById("retry-logout-btn").trigger("click");
  assert.equal(logoutAttempts, 2);
  assert.equal(lastLogoutCsrf, "csrf-live-999");
  assert.equal(app.api.getCsrfToken(), null);
  assert.equal(doc.getElementById("retry-logout-btn").classList.contains("is-hidden"), true);
  assert.match(alertEl.textContent, /您已安全退出登录/);

  // 401 on logout (session already expired on server) also confirms logout and clears token
  app.api.setCsrfToken("csrf-expired-1");
  networkDown = "401";
  const origLogout = app.performLogout;
  // Override mock behavior via closure flag
  let expiredResult = false;
  expiredResult = await origLogout();
  assert.equal(expiredResult, true);
  assert.equal(app.api.getCsrfToken(), null);
  assert.equal(doc.getElementById("retry-logout-btn").classList.contains("is-hidden"), true);
});

test("Admin controller generates pairing tokens, supports refresh target selection, and clears token banner on reset", async () => {
  const baseDoc = createControllerMockDocument();
  baseDoc.querySelectorAll = () => [];
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  globalThis.document = baseDoc;
  globalThis.window = { location: { origin: "https://hub.example.com" } };

  const posted = [];
  const deleted = [];
  let activeTokens = [
    {
      id: "pair_init_1",
      account_id: null,
      mode: "create_disabled",
      label: "初始令牌",
      created_at: 1700000000,
      expires_at: 1700000300,
    },
  ];

  const mockFetch = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    if (url === "/api/admin/accounts" && method === "GET") {
      return new Response(
        JSON.stringify({
          accounts: [
            {
              id: "acc_existing",
              label: "主账号",
              cookie_preview: "__Secure-1PSID=abcd...efgh; 1PSIDTS=present",
              cookie_fingerprint: "1234567890abcdef",
              proxy_masked: null,
              impersonate: null,
              enabled: true,
              weight: 2,
              max_concurrency: 1,
              inflight: 0,
              draining: false,
              status: "healthy",
              consecutive_failures: 0,
              success_count: 1,
              failure_count: 0,
              cooldown_remaining_s: 0,
              available_models: ["gemini-2.5-pro"],
              last_error: null,
              last_probed_at: 1700000000,
            },
          ],
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/api/admin/extension/pairing-tokens" && method === "GET") {
      return new Response(JSON.stringify({ tokens: activeTokens }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (url === "/api/admin/extension/pairing-tokens" && method === "POST") {
      const body = JSON.parse(init.body);
      posted.push({ headers: new Headers(init.headers), body });
      const tok = {
        id: "pair_created_2",
        account_id: body.account_id || null,
        mode: body.account_id ? "refresh_existing" : "create_disabled",
        label: body.label || "",
        created_at: 1700000100,
        expires_at: 1700000400,
      };
      activeTokens = [tok];
      return new Response(
        JSON.stringify({
          pairing_token: "ghub_pair_synthetic_banner_token",
          ttl_seconds: 300,
          token: tok,
        }),
        { status: 201, headers: { "content-type": "application/json" } }
      );
    }
    if (url.startsWith("/api/admin/extension/pairing-tokens/") && method === "DELETE") {
      deleted.push(url);
      activeTokens = [];
      return new Response(JSON.stringify({ revoked: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    throw new Error(`Unexpected ${method} ${url}`);
  };

  try {
    const tabChanges = [];
    const api = createApiClient({ fetchImpl: mockFetch });
    api.setCsrfToken("csrf-admin-pair");
    const ctrl = createAdminController({
      api,
      toast: () => {},
      confirmDialog: async () => true,
      onTabChange: (tab) => tabChanges.push(tab),
    });

    assert.equal(ctrl.supportsExtensionPairing, true);
    await ctrl.switchTab("accounts");
    assert.deepEqual(tabChanges, ["accounts"]);
    assert.equal(baseDoc.getElementById("pairing-account-select").children.length, 2);
    assert.equal(baseDoc.getElementById("pairing-tokens-wrap").classList.contains("is-hidden"), false);

    // Selecting an existing account disables new-account label input
    baseDoc.getElementById("pairing-account-select").value = "acc_existing";
    await baseDoc.getElementById("pairing-account-select").trigger("change");
    assert.equal(baseDoc.getElementById("pairing-label-input").disabled, true);

    await baseDoc.getElementById("pairing-token-form").trigger("submit");
    assert.equal(posted.length, 1);
    assert.equal(posted[0].headers.get("X-CSRF-Token"), "csrf-admin-pair");
    assert.equal(posted[0].body.account_id, "acc_existing");
    assert.equal(baseDoc.getElementById("one-time-pairing-token").textContent, "ghub_pair_synthetic_banner_token");
    assert.equal(baseDoc.getElementById("pairing-service-url").textContent, "https://hub.example.com");
    assert.equal(baseDoc.getElementById("one-time-pairing-banner").classList.contains("is-hidden"), false);

    // Reset clears one-time pairing token from DOM
    ctrl.reset();
    assert.equal(baseDoc.getElementById("one-time-pairing-token").textContent, "");
    assert.equal(baseDoc.getElementById("one-time-pairing-banner").classList.contains("is-hidden"), true);
  } finally {
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
  }
});

test("Admin pairing submit guards against double submission, preserves token on refresh failure, and syncs admin hash", async () => {
  const baseDoc = createControllerMockDocument();
  baseDoc.querySelectorAll = () => [];
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const win = { location: { origin: "https://hub.example.com", hash: "#/admin/dashboard" } };
  globalThis.document = baseDoc;
  globalThis.window = win;

  const postGate = deferred();
  let postCount = 0;
  let failAccountsRefresh = true;
  const toasts = [];

  const mockFetch = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    if (url === "/api/admin/accounts" && method === "GET") {
      if (failAccountsRefresh) {
        return new Response(JSON.stringify({ detail: "Temporary accounts refresh failure" }), {
          status: 500,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ accounts: [] }), { status: 200, headers: { "content-type": "application/json" } });
    }
    if (url === "/api/admin/extension/pairing-tokens" && method === "GET") {
      return new Response(JSON.stringify({ tokens: [] }), { status: 200, headers: { "content-type": "application/json" } });
    }
    if (url === "/api/admin/extension/pairing-tokens" && method === "POST") {
      postCount += 1;
      await postGate.promise;
      return new Response(
        JSON.stringify({
          pairing_token: "ghub_pair_synthetic_reentrancy_ok",
          ttl_seconds: 300,
          token: { id: "pair_r1", account_id: null, mode: "create_disabled", label: "A", expires_at: 1700000500 },
        }),
        { status: 201, headers: { "content-type": "application/json" } }
      );
    }
    if (url === "/api/info") {
      return new Response(JSON.stringify({ version: "0.1.0", capabilities: { streaming: true } }), { status: 200, headers: { "content-type": "application/json" } });
    }
    if (url === "/health") {
      return new Response(JSON.stringify({ status: "ok", ready: false, pool: { ready: false, reason: "no_enabled_accounts" } }), { status: 200, headers: { "content-type": "application/json" } });
    }
    if (url === "/api/auth/status") {
      return new Response(JSON.stringify({ initialized: true, authenticated: true, csrf_token: "csrf-sync" }), { status: 200, headers: { "content-type": "application/json" } });
    }
    throw new Error(`Unexpected ${method} ${url}`);
  };

  try {
    const api = createApiClient({ fetchImpl: mockFetch });
    api.setCsrfToken("csrf-pair-guard");
    const ctrl = createAdminController({
      api,
      toast: (msg, kind) => toasts.push({ msg, kind }),
      confirmDialog: async () => true,
      onTabChange: (tab) => {
        win.location.hash = `#/admin/${tab}`;
      },
    });

    await ctrl.switchTab("accounts");
    assert.equal(win.location.hash, "#/admin/accounts");

    let defaultPreventedCount = 0;
    const fakeEvent = {
      preventDefault() {
        defaultPreventedCount += 1;
      },
    };
    const firstSubmit = baseDoc.getElementById("pairing-token-form").trigger("submit", fakeEvent);
    const secondSubmit = baseDoc.getElementById("pairing-token-form").trigger("submit", fakeEvent);
    assert.equal(defaultPreventedCount, 2);
    assert.equal(baseDoc.getElementById("create-pairing-token-btn").disabled, true);

    postGate.resolve();
    await Promise.all([firstSubmit, secondSubmit]);

    assert.equal(postCount, 1);
    assert.equal(baseDoc.getElementById("create-pairing-token-btn").disabled, false);
    assert.equal(baseDoc.getElementById("one-time-pairing-token").textContent, "ghub_pair_synthetic_reentrancy_ok");
    assert.equal(baseDoc.getElementById("one-time-pairing-banner").classList.contains("is-hidden"), false);
    assert.ok(toasts.some((t) => t.kind === "ok" && t.msg.includes("已生成")));
    assert.ok(toasts.some((t) => t.kind === "error" && t.msg.includes("刷新列表失败")));

    // Verify bootstrapApp keeps hash synced via sidebarPoolPill / admin tab transitions
    failAccountsRefresh = false;
    const appDoc = createControllerMockDocument();
    appDoc.querySelectorAll = () => [];
    globalThis.document = appDoc;
    const appWin = { location: { origin: "https://hub.example.com", hash: "#/admin/dashboard" } };
    globalThis.window = appWin;

    const app = bootstrapApp({
      doc: appDoc,
      win: appWin,
      fetchImpl: mockFetch,
      markdownRenderer: makeFakeMarkdown(),
      chatControllerFactory: () => ({
        init: async () => {},
        applyCapabilities: () => {},
        refreshModelsAndPool: async () => {},
        refreshAccountLabels: async () => {},
        reset: () => {},
      }),
      autoStart: false,
    });
    await app.start();
    assert.equal(appWin.location.hash, "#/admin/dashboard");
    await appDoc.getElementById("sidebar-pool-pill").trigger("click");
    assert.equal(appWin.location.hash, "#/admin/accounts");
  } finally {
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
  }
});
