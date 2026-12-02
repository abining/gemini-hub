import { ApiError, extractErrorMessage, parseRetryAfter } from "./api.js";
import { consumeSseStream } from "./sse.js";

export function formatTimestamp(ts) {
  if (!ts || !Number.isFinite(Number(ts))) return "";
  const d = new Date(Number(ts) * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function poolReasonText(reason) {
  switch (reason) {
    case "no_enabled_accounts":
      return "账号池为空或所有账号已被禁用，当前无法向 Gemini 发起对话（系统不会返回假回复）。请先前往「账号池管理」添加并启用已授权账号。";
    case "all_accounts_auth_error":
      return "当前所有已启用账号均处于认证失效状态（Cookie 过期或被拒绝）。请前往「账号池管理」更新 Cookie 并重新探测。";
    case "no_healthy_accounts":
      return "当前没有健康可用的账号（可能均处于冷却期或异常状态）。请前往「账号池管理」查看详情或清除冷却。";
    default:
      return `账号池当前未就绪（${reason || "unknown"}），请前往「账号池管理」检查账号状态。`;
  }
}

export function createChatController({
  api,
  markdown,
  toast,
  confirmDialog,
  promptDialog,
  onNavigateAdminAccounts,
  onUnauthorized,
  onPoolMetaUpdate,
  closeMobileSidebar,
  doc = globalThis.document,
  fetchImpl = null,
}) {
  const targetDoc = doc;
  const doFetch = fetchImpl || ((...args) => globalThis.fetch(...args));
  const els = {
    newChatBtn: targetDoc.getElementById("new-chat-btn"),
    searchInput: targetDoc.getElementById("chat-search-input"),
    convList: targetDoc.getElementById("conversation-list"),
    activeTitle: targetDoc.getElementById("active-chat-title"),
    affinityBadge: targetDoc.getElementById("affinity-badge"),
    resetAffinityChip: targetDoc.getElementById("reset-affinity-chip"),
    modelSelect: targetDoc.getElementById("model-select"),
    renameBtn: targetDoc.getElementById("rename-chat-btn"),
    pinBtn: targetDoc.getElementById("pin-chat-btn"),
    exportMdBtn: targetDoc.getElementById("export-md-btn"),
    exportJsonBtn: targetDoc.getElementById("export-json-btn"),
    deleteBtn: targetDoc.getElementById("delete-chat-btn"),
    poolWarningBanner: targetDoc.getElementById("pool-warning-banner"),
    poolWarningDesc: targetDoc.getElementById("pool-warning-desc"),
    gotoAccountsBtn: targetDoc.getElementById("goto-accounts-btn"),
    messagesScroll: targetDoc.getElementById("messages-scroll"),
    emptyState: targetDoc.getElementById("chat-empty-state"),
    emptyPoolHint: targetDoc.getElementById("empty-pool-hint"),
    messagesList: targetDoc.getElementById("messages-list"),
    errorBanner: targetDoc.getElementById("chat-error-banner"),
    errorTitle: targetDoc.getElementById("chat-error-title"),
    errorDesc: targetDoc.getElementById("chat-error-desc"),
    retryResetBtn: targetDoc.getElementById("retry-reset-session-btn"),
    dismissErrorBtn: targetDoc.getElementById("dismiss-chat-error-btn"),
    attachmentBtn: targetDoc.getElementById("attachment-btn"),
    imageGenBtn: targetDoc.getElementById("image-gen-btn"),
    streamToggle: targetDoc.getElementById("stream-toggle"),
    resetSessionToggle: targetDoc.getElementById("reset-session-toggle"),
    capabilityNote: targetDoc.getElementById("capability-note"),
    composerForm: targetDoc.getElementById("composer-form"),
    composerInput: targetDoc.getElementById("composer-input"),
    sendBtn: targetDoc.getElementById("send-btn"),
    cancelBtn: targetDoc.getElementById("cancel-btn"),
  };

  const state = {
    conversations: [],
    activeId: null,
    activeConversation: null,
    messages: [],
    models: [],
    poolReady: true,
    poolReason: "ready",
    defaultModel: null,
    accountLabels: new Map(),
    generating: false,
    abortController: null,
    activeGeneration: null,
    selectSeq: 0,
    lastFailedPrompt: null,
    capabilities: { streaming: true, attachments: false, image_generation: false },
  };

  function accountDisplayName(accountId) {
    if (!accountId) return "";
    const label = state.accountLabels.get(accountId);
    return label ? `${label} (${accountId})` : accountId;
  }

  function applyCapabilities(info) {
    const caps = info && info.capabilities ? info.capabilities : {};
    state.capabilities = {
      streaming: caps.streaming !== false,
      attachments: Boolean(caps.attachments),
      image_generation: Boolean(caps.image_generation),
    };

    els.attachmentBtn.disabled = !state.capabilities.attachments;
    els.attachmentBtn.setAttribute("aria-disabled", String(!state.capabilities.attachments));
    els.attachmentBtn.textContent = state.capabilities.attachments ? "📎 附件" : "📎 附件（已禁用）";
    els.attachmentBtn.title = state.capabilities.attachments
      ? "上传附件"
      : "服务端 /api/info 声明 attachments=false：当前接口仅支持文本对话，未暴露多媒体上传端点";

    els.imageGenBtn.disabled = !state.capabilities.image_generation;
    els.imageGenBtn.setAttribute("aria-disabled", String(!state.capabilities.image_generation));
    els.imageGenBtn.textContent = state.capabilities.image_generation ? "🖼 生图" : "🖼 生图（已禁用）";
    els.imageGenBtn.title = state.capabilities.image_generation
      ? "图像生成"
      : "服务端 /api/info 声明 image_generation=false：当前受账号/地区限制未开放图像生成";

    if (!state.capabilities.streaming) {
      els.streamToggle.checked = false;
      els.streamToggle.disabled = true;
    } else {
      els.streamToggle.disabled = false;
    }

    const parts = [];
    parts.push(state.capabilities.streaming ? "流式输出已启用" : "流式输出已禁用");
    if (!state.capabilities.attachments) parts.push("附件已禁用");
    if (!state.capabilities.image_generation) parts.push("生图已禁用");
    els.capabilityNote.textContent = `能力边界（/api/info）：${parts.join(" · ")}`;
  }

  function clearErrorBanner() {
    els.errorBanner.classList.add("is-hidden");
    els.errorTitle.textContent = "请求失败";
    els.errorDesc.textContent = "";
    els.retryResetBtn.classList.add("is-hidden");
    state.lastFailedPrompt = null;
  }

  function showErrorBanner(title, message, { allowResetRetry = false, failedPrompt = null } = {}) {
    els.errorTitle.textContent = title || "请求失败";
    els.errorDesc.textContent = message || "发生未知错误";
    if (allowResetRetry && failedPrompt) {
      state.lastFailedPrompt = failedPrompt;
      els.retryResetBtn.classList.remove("is-hidden");
    } else {
      state.lastFailedPrompt = null;
      els.retryResetBtn.classList.add("is-hidden");
    }
    els.errorBanner.classList.remove("is-hidden");
  }

  function renderPoolReadiness() {
    if (state.poolReady) {
      els.poolWarningBanner.classList.add("is-hidden");
      els.emptyPoolHint.classList.add("is-hidden");
      els.emptyPoolHint.textContent = "";
    } else {
      const msg = poolReasonText(state.poolReason);
      els.poolWarningDesc.textContent = msg;
      els.poolWarningBanner.classList.remove("is-hidden");
      els.emptyPoolHint.textContent = msg;
      els.emptyPoolHint.classList.remove("is-hidden");
    }
  }

  function renderModelSelect() {
    const convModel = state.activeConversation ? state.activeConversation.model : null;
    const desiredValue = convModel || "";
    const seen = new Set();
    els.modelSelect.textContent = "";

    const defaultOpt = targetDoc.createElement("option");
    defaultOpt.value = "";
    defaultOpt.textContent = state.defaultModel
      ? `默认模型 (${state.defaultModel})`
      : "默认 / 自动调度";
    els.modelSelect.appendChild(defaultOpt);

    for (const m of state.models) {
      if (!m || seen.has(m)) continue;
      seen.add(m);
      const opt = targetDoc.createElement("option");
      opt.value = m;
      opt.textContent = m;
      els.modelSelect.appendChild(opt);
    }

    if (convModel && !seen.has(convModel)) {
      const customOpt = targetDoc.createElement("option");
      customOpt.value = convModel;
      customOpt.textContent = `${convModel}（当前会话）`;
      els.modelSelect.appendChild(customOpt);
    }

    els.modelSelect.value = desiredValue;
  }

  function renderTopbar() {
    const conv = state.activeConversation;
    const hasConv = Boolean(conv);
    els.activeTitle.textContent = hasConv ? conv.title : "新对话（发送首条消息自动创建）";
    els.renameBtn.disabled = !hasConv || state.generating;
    els.pinBtn.disabled = !hasConv || state.generating;
    els.exportMdBtn.disabled = !hasConv;
    els.exportJsonBtn.disabled = !hasConv;
    els.deleteBtn.disabled = !hasConv || state.generating;
    els.pinBtn.textContent = conv && conv.pinned ? "取消置顶" : "置顶";

    if (conv && (conv.account_id || conv.has_gemini_session)) {
      const accText = conv.account_id ? accountDisplayName(conv.account_id) : "已绑定上游会话";
      els.affinityBadge.textContent = `亲和绑定: ${accText}`;
      els.affinityBadge.className = "pill pill-info";
      els.resetAffinityChip.classList.remove("is-hidden");
      els.resetAffinityChip.textContent = els.resetSessionToggle.checked
        ? "已标记下次重置亲和"
        : "重置会话亲和";
    } else {
      els.affinityBadge.textContent = "自动调度（未绑定账号）";
      els.affinityBadge.className = "pill pill-neutral";
      els.resetAffinityChip.classList.add("is-hidden");
    }

    renderModelSelect();
  }

  function renderConversationList() {
    const q = els.searchInput.value.trim().toLowerCase();
    const filtered = q
      ? state.conversations.filter((c) => (c.title || "").toLowerCase().includes(q))
      : state.conversations;

    els.convList.textContent = "";
    if (filtered.length === 0) {
      const emptyEl = targetDoc.createElement("div");
      emptyEl.className = "muted-xs conv-empty-hint";
      emptyEl.textContent = q ? "没有匹配的对话" : "暂无历史对话，点击上方新建或直接发送消息";
      els.convList.appendChild(emptyEl);
      return;
    }

    for (const conv of filtered) {
      const item = targetDoc.createElement("div");
      item.className = `conv-item${conv.id === state.activeId ? " is-active" : ""}`;
      item.setAttribute("role", "listitem");

      const main = targetDoc.createElement("div");
      main.className = "conv-main";

      const titleRow = targetDoc.createElement("div");
      titleRow.className = "conv-title-row";

      if (conv.pinned) {
        const pinBadge = targetDoc.createElement("span");
        pinBadge.className = "pill pill-info";
        pinBadge.textContent = "置顶";
        titleRow.appendChild(pinBadge);
      }

      const titleSpan = targetDoc.createElement("span");
      titleSpan.className = "conv-title";
      titleSpan.textContent = conv.title || "新对话";
      titleRow.appendChild(titleSpan);

      const meta = targetDoc.createElement("div");
      meta.className = "conv-meta";
      const countSpan = targetDoc.createElement("span");
      countSpan.textContent = `${conv.message_count ?? 0} 条`;
      meta.appendChild(countSpan);

      if (conv.model) {
        const modelSpan = targetDoc.createElement("span");
        modelSpan.textContent = conv.model;
        meta.appendChild(modelSpan);
      }

      const timeSpan = targetDoc.createElement("span");
      timeSpan.textContent = formatTimestamp(conv.updated_at);
      meta.appendChild(timeSpan);

      main.append(titleRow, meta);

      const actions = targetDoc.createElement("div");
      actions.className = "conv-quick-actions";

      const pinQuick = targetDoc.createElement("button");
      pinQuick.type = "button";
      pinQuick.className = "conv-icon-btn";
      pinQuick.title = conv.pinned ? "取消置顶" : "置顶";
      pinQuick.textContent = conv.pinned ? "★" : "☆";
      pinQuick.addEventListener("click", (e) => {
        e.stopPropagation();
        togglePinConversation(conv);
      });

      const renameQuick = targetDoc.createElement("button");
      renameQuick.type = "button";
      renameQuick.className = "conv-icon-btn";
      renameQuick.title = "重命名";
      renameQuick.textContent = "✎";
      renameQuick.addEventListener("click", (e) => {
        e.stopPropagation();
        renameConversation(conv);
      });

      const delQuick = targetDoc.createElement("button");
      delQuick.type = "button";
      delQuick.className = "conv-icon-btn";
      delQuick.title = "删除";
      delQuick.textContent = "✕";
      delQuick.addEventListener("click", (e) => {
        e.stopPropagation();
        deleteConversation(conv);
      });

      actions.append(pinQuick, renameQuick, delQuick);
      item.append(main, actions);

      item.addEventListener("click", () => {
        if (state.generating) {
          toast("当前正在生成回复，请先停止生成再切换对话", "error");
          return;
        }
        selectConversation(conv.id).catch((err) => toast(err?.message || "加载对话失败", "error"));
        if (typeof closeMobileSidebar === "function") {
          closeMobileSidebar();
        }
      });

      els.convList.appendChild(item);
    }
  }

  function createMessageNode(msg) {
    const row = targetDoc.createElement("article");
    row.className = `msg-row ${msg.role === "user" ? "msg-row-user" : "msg-row-assistant"}`;
    row.dataset.msgId = msg.id || "";

    const card = targetDoc.createElement("div");
    card.className = `msg-card ${msg.role === "user" ? "msg-card-user" : "msg-card-assistant"}`;

    if (msg.role === "user") {
      const body = targetDoc.createElement("div");
      body.className = "user-text-body";
      body.textContent = msg.content || "";
      card.appendChild(body);
    } else {
      // Thoughts collapsible section
      const thoughtPanel = targetDoc.createElement("details");
      thoughtPanel.className = "thought-panel";
      if (!msg.thoughts) {
        thoughtPanel.classList.add("is-hidden");
      } else if (msg.status === "streaming") {
        thoughtPanel.open = true;
      }

      const summary = targetDoc.createElement("summary");
      summary.textContent = msg.status === "streaming" ? "思考过程（生成中...）" : "思考过程";

      const thoughtBody = targetDoc.createElement("div");
      thoughtBody.className = "thought-body";
      thoughtBody.textContent = msg.thoughts || "";

      thoughtPanel.append(summary, thoughtBody);
      card.appendChild(thoughtPanel);

      // Markdown content container
      const mdBody = targetDoc.createElement("div");
      mdBody.className = "markdown-body";
      if (msg.content) {
        markdown.renderInto(mdBody, msg.content);
      } else if (msg.status === "streaming") {
        const placeholder = targetDoc.createElement("span");
        placeholder.className = "muted-xs";
        placeholder.textContent = "正在等待模型输出...";
        mdBody.appendChild(placeholder);
      }
      card.appendChild(mdBody);

      // Status note for cancelled/error
      const statusNote = targetDoc.createElement("div");
      statusNote.className = "msg-status-note is-hidden";
      if (msg.status === "cancelled") {
        statusNote.classList.remove("is-hidden");
        statusNote.classList.add("msg-status-cancelled");
        statusNote.textContent = msg.error_message || "已停止生成，以上为已接收的部分内容。";
      } else if (msg.status === "error") {
        statusNote.classList.remove("is-hidden");
        statusNote.classList.add("msg-status-error");
        statusNote.textContent = msg.error_message || "生成过程中发生错误。";
      }
      card.appendChild(statusNote);
    }

    const footer = targetDoc.createElement("div");
    footer.className = "msg-footer";

    const metaLeft = targetDoc.createElement("div");
    metaLeft.className = "msg-meta-left";

    const roleSpan = targetDoc.createElement("span");
    roleSpan.textContent = msg.role === "user" ? "我" : "Gemini";
    metaLeft.appendChild(roleSpan);

    if (msg.model) {
      const mSpan = targetDoc.createElement("span");
      mSpan.textContent = msg.model;
      metaLeft.appendChild(mSpan);
    }

    if (msg.account_id) {
      const aSpan = targetDoc.createElement("span");
      aSpan.textContent = `账号: ${accountDisplayName(msg.account_id)}`;
      metaLeft.appendChild(aSpan);
    }

    if (msg.status && msg.status !== "completed") {
      const stSpan = targetDoc.createElement("span");
      stSpan.className = `pill ${
        msg.status === "streaming" ? "pill-info" : msg.status === "cancelled" ? "pill-warn" : "pill-danger"
      }`;
      stSpan.textContent =
        msg.status === "streaming" ? "生成中" : msg.status === "cancelled" ? "已取消" : "错误";
      metaLeft.appendChild(stSpan);
    }

    if (msg.created_at) {
      const tSpan = targetDoc.createElement("span");
      tSpan.textContent = formatTimestamp(msg.created_at);
      metaLeft.appendChild(tSpan);
    }

    const copyAllBtn = targetDoc.createElement("button");
    copyAllBtn.type = "button";
    copyAllBtn.className = "btn btn-ghost btn-xs";
    copyAllBtn.textContent = "复制";
    copyAllBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(msg.content || "");
        toast("已复制到剪贴板", "ok");
      } catch {
        toast("剪贴板写入受限，请手动选择复制", "error");
      }
    });

    footer.append(metaLeft, copyAllBtn);
    row.append(card, footer);
    return row;
  }

  function renderMessages() {
    els.messagesList.textContent = "";
    if (state.messages.length === 0) {
      els.emptyState.classList.remove("is-hidden");
      return;
    }
    els.emptyState.classList.add("is-hidden");
    for (const msg of state.messages) {
      els.messagesList.appendChild(createMessageNode(msg));
    }
    els.messagesScroll.scrollTop = els.messagesScroll.scrollHeight;
  }

  function setGeneratingUI(active) {
    state.generating = active;
    els.composerInput.disabled = active;
    els.modelSelect.disabled = active;
    els.sendBtn.classList.toggle("is-hidden", active);
    els.cancelBtn.classList.toggle("is-hidden", !active);
    els.cancelBtn.disabled = false;
    els.cancelBtn.textContent = "停止生成";
    renderTopbar();
  }

  async function refreshModelsAndPool() {
    const data = await api.get("/api/chats/models");
    state.models = Array.isArray(data.models) ? data.models : [];
    state.poolReady = Boolean(data.ready);
    state.poolReason = data.reason || "unknown";
    renderPoolReadiness();
    renderModelSelect();
    if (typeof onPoolMetaUpdate === "function") {
      onPoolMetaUpdate(data);
    }
  }

  async function refreshAccountLabels() {
    try {
      const data = await api.get("/api/admin/accounts");
      state.accountLabels.clear();
      for (const acc of data.accounts || []) {
        state.accountLabels.set(acc.id, acc.label);
      }
      renderTopbar();
    } catch {
      // Non-fatal: fallback to raw account_id if accounts list unavailable.
    }
  }

  async function loadConversations({ preserveSelection = true } = {}) {
    const data = await api.get("/api/chats");
    state.conversations = Array.isArray(data.conversations) ? data.conversations : [];
    if (!preserveSelection || (state.activeId && !state.conversations.some((c) => c.id === state.activeId))) {
      state.activeId = state.conversations[0]?.id || null;
      state.activeConversation = state.conversations[0] || null;
    }
    renderConversationList();
    renderTopbar();
  }

  async function selectConversation(chatId) {
    if (state.generating) {
      toast("当前正在生成回复，请先停止生成再切换对话", "error");
      return;
    }
    const seq = ++state.selectSeq;
    clearErrorBanner();
    const data = await api.get(`/api/chats/${encodeURIComponent(chatId)}`);
    if (seq !== state.selectSeq || state.generating) {
      return;
    }
    state.activeId = data.conversation.id;
    state.activeConversation = data.conversation;
    state.messages = Array.isArray(data.messages) ? data.messages : [];
    renderConversationList();
    renderTopbar();
    renderMessages();
  }

  async function createNewConversation({ _fromSend = false } = {}) {
    if (state.generating && !_fromSend) {
      toast("请等待当前回复完成或停止生成", "error");
      return null;
    }
    const seq = ++state.selectSeq;
    clearErrorBanner();
    const chosenModel = els.modelSelect.value || state.defaultModel || null;
    const res = await api.post("/api/chats", {
      title: "新对话",
      model: chosenModel,
    });
    if (seq !== state.selectSeq) {
      return null;
    }
    const conv = res.conversation;
    state.activeId = conv.id;
    state.activeConversation = conv;
    state.messages = [];
    await loadConversations({ preserveSelection: true });
    renderMessages();
    els.composerInput.focus();
    return conv;
  }

  async function renameConversation(conv = state.activeConversation) {
    if (!conv) return;
    const nextTitle = await promptDialog({
      title: "重命名对话",
      label: "对话标题",
      initialValue: conv.title || "",
      confirmText: "保存",
    });
    if (!nextTitle || nextTitle.trim() === "" || nextTitle.trim() === conv.title) {
      return;
    }
    const res = await api.patch(`/api/chats/${encodeURIComponent(conv.id)}`, {
      title: nextTitle.trim(),
    });
    if (state.activeId === conv.id) {
      state.activeConversation = res.conversation;
    }
    await loadConversations({ preserveSelection: true });
    toast("对话标题已更新", "ok");
  }

  async function togglePinConversation(conv = state.activeConversation) {
    if (!conv) return;
    const res = await api.patch(`/api/chats/${encodeURIComponent(conv.id)}`, {
      pinned: !conv.pinned,
    });
    if (state.activeId === conv.id) {
      state.activeConversation = res.conversation;
    }
    await loadConversations({ preserveSelection: true });
  }

  async function deleteConversation(conv = state.activeConversation) {
    if (!conv) return;
    if (state.generating && state.activeGeneration?.conversationId === conv.id) {
      toast("当前对话正在生成，请先停止生成后再删除", "error");
      return;
    }
    const ok = await confirmDialog({
      title: "删除本地对话",
      message: `确定删除对话「${conv.title}」？此操作仅删除 Hub 本地存储记录，不会删除 Google 账号内的远程对话历史。`,
      confirmText: "确认删除",
      danger: true,
    });
    if (!ok) return;

    await api.del(`/api/chats/${encodeURIComponent(conv.id)}`);
    if (state.activeId === conv.id) {
      state.selectSeq += 1;
      state.activeId = null;
      state.activeConversation = null;
      state.messages = [];
    }
    await loadConversations({ preserveSelection: true });
    if (state.activeId) {
      await selectConversation(state.activeId);
    } else {
      renderMessages();
    }
    toast("已删除本地对话", "ok");
  }

  async function exportConversation(format) {
    if (!state.activeId || !state.activeConversation) return;
    try {
      const res = await api.request(
        `/api/chats/${encodeURIComponent(state.activeId)}/export?format=${encodeURIComponent(format)}`,
        { expectBlob: true }
      );
      const blob = await res.blob();
      const safeTitle = (state.activeConversation.title || "conversation")
        .replace(/[^A-Za-z0-9_\-\u4e00-\u9fff]+/g, "_")
        .replace(/^_+|_+$/g, "")
        .slice(0, 48) || "conversation";
      const url = URL.createObjectURL(blob);
      const link = targetDoc.createElement("a");
      link.href = url;
      link.download = `${safeTitle}.${format}`;
      targetDoc.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      toast(err.message || "导出失败", "error");
    }
  }

  function updateAssistantDom(msgObj, domNode) {
    const thoughtPanel = domNode.querySelector(".thought-panel");
    const thoughtSummary = thoughtPanel?.querySelector("summary");
    const thoughtBody = thoughtPanel?.querySelector(".thought-body");
    const mdBody = domNode.querySelector(".markdown-body");
    const statusNote = domNode.querySelector(".msg-status-note");

    if (thoughtPanel && thoughtBody && thoughtSummary) {
      if (msgObj.thoughts) {
        thoughtPanel.classList.remove("is-hidden");
        thoughtBody.textContent = msgObj.thoughts;
        thoughtSummary.textContent =
          msgObj.status === "streaming" ? "思考过程（生成中...）" : "思考过程";
        if (msgObj.status === "streaming" && !thoughtPanel.dataset.userToggled) {
          thoughtPanel.open = true;
        }
      }
    }

    if (mdBody) {
      if (msgObj.content) {
        markdown.renderInto(mdBody, msgObj.content);
      } else if (msgObj.status === "streaming") {
        mdBody.textContent = "";
        const ph = targetDoc.createElement("span");
        ph.className = "muted-xs";
        ph.textContent = "正在思考与生成回复...";
        mdBody.appendChild(ph);
      } else {
        mdBody.textContent = "";
      }
    }

    if (statusNote) {
      statusNote.classList.add("is-hidden");
      statusNote.classList.remove("msg-status-cancelled", "msg-status-error");
      if (msgObj.status === "cancelled") {
        statusNote.classList.remove("is-hidden");
        statusNote.classList.add("msg-status-cancelled");
        statusNote.textContent = msgObj.error_message || "已停止生成，保留已输出内容。";
      } else if (msgObj.status === "error") {
        statusNote.classList.remove("is-hidden");
        statusNote.classList.add("msg-status-error");
        statusNote.textContent = msgObj.error_message || "流式生成出错。";
      }
    }

    // Update footer metadata pills/account label
    const metaLeft = domNode.querySelector(".msg-meta-left");
    if (metaLeft) {
      metaLeft.textContent = "";
      const roleSpan = targetDoc.createElement("span");
      roleSpan.textContent = "Gemini";
      metaLeft.appendChild(roleSpan);
      if (msgObj.model) {
        const mSpan = targetDoc.createElement("span");
        mSpan.textContent = msgObj.model;
        metaLeft.appendChild(mSpan);
      }
      if (msgObj.account_id) {
        const aSpan = targetDoc.createElement("span");
        aSpan.textContent = `账号: ${accountDisplayName(msgObj.account_id)}`;
        metaLeft.appendChild(aSpan);
      }
      if (msgObj.status && msgObj.status !== "completed") {
        const stSpan = targetDoc.createElement("span");
        stSpan.className = `pill ${
          msgObj.status === "streaming" ? "pill-info" : msgObj.status === "cancelled" ? "pill-warn" : "pill-danger"
        }`;
        stSpan.textContent =
          msgObj.status === "streaming" ? "生成中" : msgObj.status === "cancelled" ? "已取消" : "错误";
        metaLeft.appendChild(stSpan);
      }
      if (msgObj.created_at) {
        const tSpan = targetDoc.createElement("span");
        tSpan.textContent = formatTimestamp(msgObj.created_at);
        metaLeft.appendChild(tSpan);
      }
    }

    els.messagesScroll.scrollTop = els.messagesScroll.scrollHeight;
  }

  async function sendMessage(rawText, { forceResetSession = false } = {}) {
    const content = (rawText || "").trim();
    if (!content || state.generating) return;

    // Invalidate any pending conversation selection immediately before awaiting anything.
    state.selectSeq += 1;
    clearErrorBanner();
    setGeneratingUI(true);

    let conv = state.activeConversation;
    let tempUserMsg = null;
    let liveAssistantMsg = null;
    let userNode = null;
    let asstNode = null;
    let genCtx = null;

    try {
      if (!conv) {
        conv = await createNewConversation({ _fromSend: true });
        if (!conv) {
          els.composerInput.value = content;
          return;
        }
      }

      const selectedModel = els.modelSelect.value || conv.model || state.defaultModel || null;
      const useStream = Boolean(els.streamToggle.checked && state.capabilities.streaming);
      const resetSession = Boolean(forceResetSession || els.resetSessionToggle.checked);

      tempUserMsg = {
        id: `tmp_user_${Date.now()}`,
        role: "user",
        content,
        model: selectedModel,
        status: "completed",
        created_at: Date.now() / 1000,
      };

      liveAssistantMsg = {
        id: `tmp_asst_${Date.now()}`,
        role: "assistant",
        content: "",
        thoughts: "",
        model: selectedModel,
        account_id: null,
        status: "streaming",
        error_message: null,
        created_at: Date.now() / 1000,
      };

      state.messages.push(tempUserMsg, liveAssistantMsg);
      els.emptyState.classList.add("is-hidden");
      userNode = createMessageNode(tempUserMsg);
      asstNode = createMessageNode(liveAssistantMsg);
      const thoughtPanel = asstNode.querySelector(".thought-panel");
      if (thoughtPanel) {
        thoughtPanel.addEventListener("toggle", () => {
          thoughtPanel.dataset.userToggled = "1";
        });
      }
      els.messagesList.append(userNode, asstNode);
      els.messagesScroll.scrollTop = els.messagesScroll.scrollHeight;

      els.composerInput.value = "";
      els.resetSessionToggle.checked = false;

      const abortController = new AbortController();
      genCtx = {
        conversationId: conv.id,
        abortController,
        fallbackTimer: null,
        cancelledUnconfirmed: false,
      };
      state.activeGeneration = genCtx;
      state.abortController = abortController;

      if (!useStream) {
        const res = await api.post(
          `/api/chats/${encodeURIComponent(conv.id)}/messages`,
          {
            content,
            model: selectedModel,
            stream: false,
            reset_session: resetSession,
          },
          { signal: abortController.signal }
        );
        if (res && res.cancelled) {
          liveAssistantMsg.status = "cancelled";
          liveAssistantMsg.error_message = "已取消生成";
          updateAssistantDom(liveAssistantMsg, asstNode);
        } else if (res && res.assistant_message) {
          Object.assign(liveAssistantMsg, res.assistant_message);
          updateAssistantDom(liveAssistantMsg, asstNode);
        } else {
          const msg = "服务端未返回有效回复数据，无法确认是否完成。";
          liveAssistantMsg.status = "error";
          liveAssistantMsg.error_message = msg;
          updateAssistantDom(liveAssistantMsg, asstNode);
          showErrorBanner("回复异常", msg);
        }
      } else {
        const headers = {
          "Content-Type": "application/json",
        };
        if (api.getCsrfToken()) {
          headers["X-CSRF-Token"] = api.getCsrfToken();
        }
        const response = await doFetch(`/api/chats/${encodeURIComponent(conv.id)}/messages`, {
          method: "POST",
          headers,
          body: JSON.stringify({
            content,
            model: selectedModel,
            stream: true,
            reset_session: resetSession,
          }),
          credentials: "same-origin",
          signal: abortController.signal,
        });

        const retryAfter = parseRetryAfter(response.headers.get("Retry-After"));
        if (!response.ok) {
          let parsed = null;
          const ctype = response.headers.get("content-type") || "";
          try {
            parsed = ctype.includes("application/json") ? await response.json() : await response.text();
          } catch {
            parsed = null;
          }
          const { message, code } = extractErrorMessage(parsed, response.status);
          if (response.status === 401 && typeof onUnauthorized === "function") {
            onUnauthorized(message);
          }
          throw new ApiError(message, {
            status: response.status,
            code,
            retryAfter,
            payload: parsed,
          });
        }

        let terminalSeen = false;
        await consumeSseStream(response, (evt) => {
          const payload = !evt.parseError && evt.data && typeof evt.data === "object" ? evt.data : {};
          switch (evt.event) {
            case "meta": {
              if (payload.account_id) liveAssistantMsg.account_id = payload.account_id;
              if (payload.model) liveAssistantMsg.model = payload.model;
              if (payload.assistant_message_id) liveAssistantMsg.id = payload.assistant_message_id;
              updateAssistantDom(liveAssistantMsg, asstNode);
              break;
            }
            case "thought": {
              if (typeof payload.delta === "string" && payload.delta.length > 0) {
                liveAssistantMsg.thoughts = (liveAssistantMsg.thoughts || "") + payload.delta;
                updateAssistantDom(liveAssistantMsg, asstNode);
              }
              break;
            }
            case "delta": {
              if (typeof payload.delta === "string" && payload.delta.length > 0) {
                liveAssistantMsg.content = (liveAssistantMsg.content || "") + payload.delta;
                updateAssistantDom(liveAssistantMsg, asstNode);
              }
              break;
            }
            case "done": {
              if (evt.parseError || !evt.data || typeof evt.data !== "object") {
                break;
              }
              terminalSeen = true;
              if (payload.message && typeof payload.message === "object") {
                Object.assign(liveAssistantMsg, payload.message);
              } else {
                liveAssistantMsg.status = "completed";
              }
              if (payload.account_id) {
                liveAssistantMsg.account_id = payload.account_id;
              }
              updateAssistantDom(liveAssistantMsg, asstNode);
              break;
            }
            case "cancelled": {
              terminalSeen = true;
              if (typeof payload.partial_content === "string" && payload.partial_content.length > 0) {
                liveAssistantMsg.content = payload.partial_content;
              }
              liveAssistantMsg.status = "cancelled";
              liveAssistantMsg.error_message = "生成已取消";
              updateAssistantDom(liveAssistantMsg, asstNode);
              break;
            }
            case "error": {
              terminalSeen = true;
              liveAssistantMsg.status = "error";
              liveAssistantMsg.error_message =
                typeof payload.message === "string" && payload.message
                  ? payload.message
                  : "上游生成失败";
              updateAssistantDom(liveAssistantMsg, asstNode);
              showErrorBanner(`生成错误${payload.code ? ` (${payload.code})` : ""}`, liveAssistantMsg.error_message);
              break;
            }
            default:
              break;
          }
        });

        if (!terminalSeen && liveAssistantMsg.status === "streaming") {
          const hasPartial = Boolean(liveAssistantMsg.content || liveAssistantMsg.thoughts);
          const interruptMsg = hasPartial
            ? "流式连接意外中断（未收到服务端完成确认），以上为中断前已接收的部分内容。"
            : "连接提前中断，未收到模型响应与服务端完成确认。";
          liveAssistantMsg.status = "error";
          liveAssistantMsg.error_message = interruptMsg;
          updateAssistantDom(liveAssistantMsg, asstNode);
          showErrorBanner("流式连接中断", interruptMsg);
        }
      }

      // Sync conversation metadata (title auto-update, account affinity) cleanly
      await Promise.all([
        loadConversations({ preserveSelection: true }),
        refreshModelsAndPool().catch(() => {}),
      ]);
      const updated = state.conversations.find((c) => c.id === conv.id);
      if (updated) {
        state.activeConversation = updated;
        renderTopbar();
      }
    } catch (err) {
      if (err && err.name === "AbortError" && liveAssistantMsg && asstNode) {
        if (genCtx && genCtx.cancelledUnconfirmed) {
          const msg = "服务端返回取消未生效（cancelled: false），已强制断开本地连接并保留已接收内容。";
          liveAssistantMsg.status = "error";
          liveAssistantMsg.error_message = msg;
          updateAssistantDom(liveAssistantMsg, asstNode);
          showErrorBanner("取消未确认", msg);
        } else {
          liveAssistantMsg.status = "cancelled";
          liveAssistantMsg.error_message = "连接已中止（已保留已接收内容）";
          updateAssistantDom(liveAssistantMsg, asstNode);
        }
      } else if (liveAssistantMsg && userNode && asstNode) {
        // Remove optimistic empty bubbles when request failed before streaming started
        if (!liveAssistantMsg.content && !liveAssistantMsg.thoughts) {
          state.messages = state.messages.filter(
            (m) => m.id !== tempUserMsg.id && m.id !== liveAssistantMsg.id
          );
          userNode.remove();
          asstNode.remove();
          if (state.messages.length === 0) {
            els.emptyState.classList.remove("is-hidden");
          }
          els.composerInput.value = content;
        } else {
          liveAssistantMsg.status = "error";
          liveAssistantMsg.error_message = err.message || "请求失败";
          updateAssistantDom(liveAssistantMsg, asstNode);
        }

        const retryHint = err.retryAfter ? `（建议 ${err.retryAfter} 秒后重试）` : "";
        const fullMsg = `${err.message || "发送失败"}${retryHint}`;
        const lower = (err.message || "").toLowerCase();
        const isAffinityIssue =
          Boolean(conv && (conv.account_id || conv.has_gemini_session)) &&
          (lower.includes("pinned") || err.status === 503 || err.status === 429);
        showErrorBanner(
          `发送失败${err.status ? ` (HTTP ${err.status})` : ""}`,
          fullMsg,
          { allowResetRetry: isAffinityIssue, failedPrompt: content }
        );
      } else {
        els.composerInput.value = content;
        showErrorBanner(
          `发送失败${err?.status ? ` (HTTP ${err.status})` : ""}`,
          err?.message || "创建对话或发起请求失败"
        );
      }
    } finally {
      if (genCtx?.fallbackTimer) {
        clearTimeout(genCtx.fallbackTimer);
        genCtx.fallbackTimer = null;
      }
      if (state.activeGeneration === genCtx) {
        state.activeGeneration = null;
      }
      if (genCtx && state.abortController === genCtx.abortController) {
        state.abortController = null;
      }
      setGeneratingUI(false);
    }
  }

  async function cancelActiveGeneration() {
    const genCtx = state.activeGeneration;
    if (!state.generating || !genCtx || !genCtx.conversationId) return;
    const targetId = genCtx.conversationId;
    const controller = genCtx.abortController;

    els.cancelBtn.disabled = true;
    els.cancelBtn.textContent = "正在停止...";
    if (genCtx.fallbackTimer) {
      clearTimeout(genCtx.fallbackTimer);
    }
    genCtx.fallbackTimer = setTimeout(() => {
      genCtx.fallbackTimer = null;
      if (!controller.signal.aborted) {
        controller.abort();
      }
    }, 2500);

    try {
      const res = await api.post(`/api/chats/${encodeURIComponent(targetId)}/cancel`, {});
      if (!res || res.cancelled !== true) {
        if (genCtx.fallbackTimer) {
          clearTimeout(genCtx.fallbackTimer);
          genCtx.fallbackTimer = null;
        }
        if (state.activeGeneration === genCtx && !controller.signal.aborted) {
          genCtx.cancelledUnconfirmed = true;
          controller.abort();
        }
      }
    } catch {
      if (genCtx.fallbackTimer) {
        clearTimeout(genCtx.fallbackTimer);
        genCtx.fallbackTimer = null;
      }
      if (state.activeGeneration === genCtx && !controller.signal.aborted) {
        controller.abort();
      }
    }
  }

  function bindEvents() {
    els.newChatBtn.addEventListener("click", () => {
      createNewConversation().catch((err) => toast(err.message, "error"));
      if (typeof closeMobileSidebar === "function") closeMobileSidebar();
    });

    els.searchInput.addEventListener("input", renderConversationList);

    els.modelSelect.addEventListener("change", async () => {
      const conv = state.activeConversation;
      if (!conv) return;
      try {
        const res = await api.patch(`/api/chats/${encodeURIComponent(conv.id)}`, {
          model: els.modelSelect.value || null,
        });
        state.activeConversation = res.conversation;
        await loadConversations({ preserveSelection: true });
      } catch (err) {
        toast(err.message || "模型切换失败", "error");
      }
    });

    els.resetAffinityChip.addEventListener("click", () => {
      els.resetSessionToggle.checked = !els.resetSessionToggle.checked;
      renderTopbar();
    });

    els.resetSessionToggle.addEventListener("change", renderTopbar);

    els.renameBtn.addEventListener("click", () => renameConversation());
    els.pinBtn.addEventListener("click", () => togglePinConversation());
    els.exportMdBtn.addEventListener("click", () => exportConversation("md"));
    els.exportJsonBtn.addEventListener("click", () => exportConversation("json"));
    els.deleteBtn.addEventListener("click", () => deleteConversation());

    els.gotoAccountsBtn.addEventListener("click", () => {
      if (typeof onNavigateAdminAccounts === "function") {
        onNavigateAdminAccounts();
      }
    });

    els.dismissErrorBtn.addEventListener("click", clearErrorBanner);
    els.retryResetBtn.addEventListener("click", () => {
      const prompt = state.lastFailedPrompt;
      if (prompt) {
        sendMessage(prompt, { forceResetSession: true });
      }
    });

    els.composerForm.addEventListener("submit", (e) => {
      e.preventDefault();
      sendMessage(els.composerInput.value);
    });

    els.composerInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendMessage(els.composerInput.value);
      }
    });

    els.cancelBtn.addEventListener("click", cancelActiveGeneration);
  }

  async function init() {
    clearErrorBanner();
    try {
      const settingsRes = await api.get("/api/admin/settings");
      state.defaultModel = settingsRes?.settings?.default_model || null;
    } catch {
      state.defaultModel = null;
    }
    await Promise.all([
      refreshModelsAndPool(),
      refreshAccountLabels(),
      loadConversations({ preserveSelection: false }),
    ]);
    if (state.activeId) {
      await selectConversation(state.activeId);
    } else {
      renderMessages();
      renderTopbar();
    }
  }

  bindEvents();

  return {
    init,
    applyCapabilities,
    refreshModelsAndPool,
    refreshAccountLabels,
    loadConversations,
    selectConversation,
    sendMessage,
    cancelActiveGeneration,
    getSnapshot() {
      return {
        activeId: state.activeId,
        activeConversation: state.activeConversation ? { ...state.activeConversation } : null,
        generating: state.generating,
        activeGenerationId: state.activeGeneration?.conversationId || null,
        selectSeq: state.selectSeq,
        messages: state.messages.map((m) => ({ ...m })),
      };
    },
    reset() {
      state.selectSeq += 1;
      if (state.activeGeneration?.fallbackTimer) {
        clearTimeout(state.activeGeneration.fallbackTimer);
        state.activeGeneration.fallbackTimer = null;
      }
      if (state.abortController) {
        state.abortController.abort();
        state.abortController = null;
      }
      state.activeGeneration = null;
      state.conversations = [];
      state.activeId = null;
      state.activeConversation = null;
      state.messages = [];
      state.generating = false;
      clearErrorBanner();
    },
  };
}
