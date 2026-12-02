/**
 * Safe Markdown renderer using vendored marked + DOMPurify.
 * Security guarantees:
 * - No raw HTML injection (DOMPurify strict allowlist + raw HTML escaped at parser layer).
 * - Strict link protocol restriction: only http:, https:, mailto:, or #fragment.
 * - No inline style attributes or dangerous tags.
 * - Safe code-block wrapping with language label and copy button via textContent.
 */

const ALLOWED_TAGS = [
  "h1", "h2", "h3", "h4", "h5", "h6",
  "p", "br", "hr", "blockquote", "pre", "code",
  "ul", "ol", "li", "strong", "em", "del", "s",
  "sub", "sup", "a", "table", "thead", "tbody",
  "tr", "th", "td", "details", "summary", "span",
];

const ALLOWED_ATTR = ["href", "title", "class", "open"];

const FORBID_TAGS = [
  "style", "script", "iframe", "object", "embed",
  "svg", "math", "form", "input", "textarea",
  "select", "button", "link", "meta", "base", "img",
];

const FORBID_ATTR = ["style", "onerror", "onload", "onclick", "onmouseover", "srcdoc", "ping", "download"];

export function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function isSafeHref(rawHref) {
  if (typeof rawHref !== "string") return false;
  const trimmed = rawHref.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("#")) return true;
  if (trimmed.startsWith("//") || trimmed.startsWith("\\\\")) return false;
  const cleaned = trimmed.replace(/[\u0000-\u0020]+/g, "");
  const match = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(cleaned);
  if (!match) {
    return false;
  }
  const scheme = match[1].toLowerCase();
  return scheme === "http" || scheme === "https" || scheme === "mailto";
}

export function createMarkdownRenderer({ markedLib = null, purifyLib = null, doc = null, onCopyCode = null } = {}) {
  const mLib = markedLib || globalThis.marked;
  const pLib = purifyLib || globalThis.DOMPurify;
  const targetDoc = doc || globalThis.document;

  if (!mLib || typeof mLib.Marked !== "function") {
    throw new Error("Marked library is unavailable.");
  }
  if (!pLib || typeof pLib.sanitize !== "function") {
    throw new Error("DOMPurify library is unavailable.");
  }

  const renderer = new mLib.Renderer();
  renderer.html = (token) => {
    const raw = typeof token === "string" ? token : (token && typeof token.text === "string" ? token.text : "");
    return escapeHtml(raw);
  };

  const markedInstance = new mLib.Marked({
    gfm: true,
    breaks: true,
    renderer,
  });

  function sanitizeHtml(rawHtml) {
    return pLib.sanitize(rawHtml, {
      ALLOWED_TAGS,
      ALLOWED_ATTR,
      FORBID_TAGS,
      FORBID_ATTR,
      ALLOW_DATA_ATTR: false,
      ALLOW_ARIA_ATTR: false,
      ALLOWED_URI_REGEXP: /^(?:https?:\/\/|mailto:|#)/i,
    });
  }

  function sanitizeLinksAndEnhance(container) {
    const anchors = container.querySelectorAll("a");
    for (const anchor of anchors) {
      const href = anchor.getAttribute("href");
      if (!isSafeHref(href)) {
        const replacement = targetDoc.createElement("span");
        replacement.textContent = anchor.textContent || "";
        replacement.className = "blocked-link";
        anchor.replaceWith(replacement);
        continue;
      }
      const trimmed = href.trim();
      if (!trimmed.startsWith("#")) {
        anchor.setAttribute("target", "_blank");
        anchor.setAttribute("rel", "noopener noreferrer nofollow");
      }
      anchor.setAttribute("href", trimmed);
    }

    const preNodes = Array.from(container.querySelectorAll("pre"));
    for (const pre of preNodes) {
      const codeEl = pre.querySelector("code");
      let langLabel = "text";
      if (codeEl && typeof codeEl.className === "string") {
        const match = /\blanguage-([a-zA-Z0-9_+-]{1,32})\b/.exec(codeEl.className);
        if (match) {
          langLabel = match[1];
        }
      }

      const wrapper = targetDoc.createElement("div");
      wrapper.className = "code-block";

      const header = targetDoc.createElement("div");
      header.className = "code-block-header";

      const langSpan = targetDoc.createElement("span");
      langSpan.textContent = langLabel;

      const copyBtn = targetDoc.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "code-copy-btn";
      copyBtn.textContent = "复制代码";
      copyBtn.addEventListener("click", () => {
        const textToCopy = (codeEl ? codeEl.textContent : pre.textContent) || "";
        if (typeof onCopyCode === "function") {
          onCopyCode(textToCopy, copyBtn);
        } else if (globalThis.navigator?.clipboard?.writeText) {
          globalThis.navigator.clipboard.writeText(textToCopy).then(() => {
            copyBtn.textContent = "已复制";
            setTimeout(() => {
              copyBtn.textContent = "复制代码";
            }, 1500);
          }).catch(() => {});
        }
      });

      header.append(langSpan, copyBtn);
      pre.parentNode.insertBefore(wrapper, pre);
      wrapper.append(header, pre);
    }
  }

  function renderInto(container, markdownText) {
    const src = typeof markdownText === "string" ? markdownText : "";
    if (!src.trim()) {
      container.textContent = "";
      return;
    }
    const rawHtml = markedInstance.parse(src);
    const cleanHtml = sanitizeHtml(rawHtml);
    container.innerHTML = cleanHtml;
    sanitizeLinksAndEnhance(container);
  }

  return {
    renderInto,
    sanitizeHtml,
    parseToSanitizedHtml(markdownText) {
      const rawHtml = markedInstance.parse(typeof markdownText === "string" ? markdownText : "");
      return sanitizeHtml(rawHtml);
    },
  };
}
