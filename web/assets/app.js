import { createApiClient } from "./api.js";
import { createMarkdownRenderer } from "./markdown.js";
import { createChatController } from "./chat.js";
import { createAdminController } from "./admin.js";

function createToastManager(container, doc = globalThis.document) {
  return function showToast(message, type = "info") {
    const item = doc.createElement("div");
    item.className = `toast ${type === "ok" ? "toast-ok" : type === "error" ? "toast-error" : ""}`;
    item.textContent = String(message || "");
    container.appendChild(item);
    setTimeout(() => {
      item.remove();
    }, 3600);
  };
}

function createDialogManager(doc = globalThis.document) {
  const backdrop = doc.getElementById("dialog-modal");
  const titleEl = doc.getElementById("dialog-title");
  const msgEl = doc.getElementById("dialog-message");
  const inputWrap = doc.getElementById("dialog-input-wrap");
  const inputLabel = doc.getElementById("dialog-input-label");
  const inputEl = doc.getElementById("dialog-input");
  const form = doc.getElementById("dialog-form");
  const closeBtn = doc.getElementById("dialog-close-btn");
  const cancelBtn = doc.getElementById("dialog-cancel-btn");
  const confirmBtn = doc.getElementById("dialog-confirm-btn");

  let activeResolver = null;
  let activeMode = "confirm";

  function settle(value) {
    backdrop.classList.add("is-hidden");
    if (activeResolver) {
      const resolve = activeResolver;
      activeResolver = null;
      resolve(value);
    }
  }

  closeBtn.addEventListener("click", () => settle(activeMode === "confirm" ? false : null));
  cancelBtn.addEventListener("click", () => settle(activeMode === "confirm" ? false : null));
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    if (activeMode === "confirm") {
      settle(true);
    } else {
      settle(inputEl.value);
    }
  });

  function confirmDialog({ title = "确认操作", message = "", confirmText = "确定", danger = false } = {}) {
    if (activeResolver) settle(false);
    activeMode = "confirm";
    titleEl.textContent = title;
    msgEl.textContent = message;
    msgEl.classList.remove("is-hidden");
    inputWrap.classList.add("is-hidden");
    confirmBtn.textContent = confirmText;
    confirmBtn.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
    backdrop.classList.remove("is-hidden");
    confirmBtn.focus();
    return new Promise((resolve) => {
      activeResolver = resolve;
    });
  }

  function promptDialog({ title = "输入", label = "", initialValue = "", confirmText = "确定" } = {}) {
    if (activeResolver) settle(null);
    activeMode = "prompt";
    titleEl.textContent = title;
    msgEl.classList.add("is-hidden");
    inputWrap.classList.remove("is-hidden");
    inputLabel.textContent = label;
    inputEl.value = initialValue;
    confirmBtn.textContent = confirmText;
    confirmBtn.className = "btn btn-primary";
    backdrop.classList.remove("is-hidden");
    inputEl.focus();
    inputEl.select();
    return new Promise((resolve) => {
      activeResolver = resolve;
    });
  }

  return { confirmDialog, promptDialog };
}

export function bootstrapApp({
  doc = globalThis.document,
  win = globalThis.window,
  fetchImpl = null,
  markdownRenderer = null,
  chatControllerFactory = createChatController,
  adminControllerFactory = createAdminController,
  autoStart = true,
} = {}) {
  const targetDoc = doc;
  const targetWin = win || { location: { hash: "" } };

  const els = {
    boot: targetDoc.getElementById("app-boot"),
    authShell: targetDoc.getElementById("auth-shell"),
    authVersionPill: targetDoc.getElementById("auth-version-pill"),
    authHealthPill: targetDoc.getElementById("auth-health-pill"),
    authLicenseNote: targetDoc.getElementById("auth-license-note"),
    authAlert: targetDoc.getElementById("auth-alert"),
    retryLogoutBtn: targetDoc.getElementById("retry-logout-btn"),
    setupForm: targetDoc.getElementById("setup-form"),
    setupPassword: targetDoc.getElementById("setup-password"),
    setupPasswordConfirm: targetDoc.getElementById("setup-password-confirm"),
    setupSubmitBtn: targetDoc.getElementById("setup-submit-btn"),
    loginForm: targetDoc.getElementById("login-form"),
    loginPassword: targetDoc.getElementById("login-password"),
    toggleLoginPwdBtn: targetDoc.getElementById("toggle-login-password"),
    loginSubmitBtn: targetDoc.getElementById("login-submit-btn"),
    workspace: targetDoc.getElementById("workspace"),
    sidebar: targetDoc.getElementById("sidebar"),
    mobileBackdrop: targetDoc.getElementById("mobile-backdrop"),
    openSidebarBtn: targetDoc.getElementById("open-sidebar-btn"),
    openSidebarAdminBtn: targetDoc.getElementById("open-sidebar-admin-btn"),
    closeSidebarBtn: targetDoc.getElementById("close-sidebar-btn"),
    sidebarVersion: targetDoc.getElementById("sidebar-version"),
    navChatBtn: targetDoc.getElementById("nav-chat-btn"),
    navAdminBtn: targetDoc.getElementById("nav-admin-btn"),
    chatSidebarSection: targetDoc.getElementById("chat-sidebar-section"),
    adminSidebarSection: targetDoc.getElementById("admin-sidebar-section"),
    chatView: targetDoc.getElementById("chat-view"),
    adminView: targetDoc.getElementById("admin-view"),
    sidebarPoolPill: targetDoc.getElementById("sidebar-pool-pill"),
    sidebarPoolDot: targetDoc.getElementById("sidebar-pool-dot"),
    sidebarPoolText: targetDoc.getElementById("sidebar-pool-text"),
    logoutBtn: targetDoc.getElementById("logout-btn"),
  };

  const toast = createToastManager(targetDoc.getElementById("toast-container"), targetDoc);
  const { confirmDialog, promptDialog } = createDialogManager(targetDoc);

  const VALID_ADMIN_TABS = new Set(["dashboard", "accounts", "keys", "logs", "settings"]);
  let currentMode = "chat";
  let currentAdminTab = "dashboard";
  let lockoutTimer = null;

  function syncHash(nextHash) {
    if (!targetWin || !targetWin.location) return;
    if (targetWin.location.hash !== nextHash) {
      targetWin.location.hash = nextHash;
    }
  }

  function resolveAdminTabFromHash(rawHash) {
    const hash = String(rawHash || "").toLowerCase();
    if (!hash.startsWith("#/admin/")) return null;
    const tab = hash.replace("#/admin/", "").split("/")[0];
    return VALID_ADMIN_TABS.has(tab) ? tab : "dashboard";
  }

  function openMobileSidebar() {
    els.sidebar.classList.add("is-open");
    els.mobileBackdrop.classList.remove("is-hidden");
  }

  function closeMobileSidebar() {
    els.sidebar.classList.remove("is-open");
    els.mobileBackdrop.classList.add("is-hidden");
  }

  function updateSidebarPoolStatus(meta) {
    if (!meta) return;
    const ready = Boolean(meta.ready);
    const reason = meta.reason || "";
    if (ready) {
      els.sidebarPoolDot.className = "status-dot is-ok";
      els.sidebarPoolText.textContent =
        typeof meta.healthy === "number" && typeof meta.enabled === "number"
          ? `池就绪 (${meta.healthy}/${meta.enabled} 健康)`
          : "账号池已就绪";
    } else if (reason === "all_accounts_auth_error") {
      els.sidebarPoolDot.className = "status-dot is-error";
      els.sidebarPoolText.textContent = "账号认证失效";
    } else {
      els.sidebarPoolDot.className = "status-dot is-warn";
      els.sidebarPoolText.textContent = reason === "no_enabled_accounts" ? "无可用账号" : "账号池冷却/异常";
    }
  }

  let chatController = null;
  let adminController = null;

  function showAuthAlert(msg, alertType = "error") {
    els.authAlert.textContent = msg;
    els.authAlert.classList.remove("is-hidden", "alert-error", "alert-ok");
    els.authAlert.classList.add(alertType === "ok" ? "alert-ok" : "alert-error");
  }

  function clearAuthAlert() {
    els.authAlert.textContent = "";
    els.authAlert.classList.add("is-hidden");
    els.authAlert.classList.remove("alert-ok");
    els.authAlert.classList.add("alert-error");
  }

  function showAuthView({ initialized, message = "", alertType = "error", showRetryLogout = false }) {
    if (lockoutTimer) {
      clearInterval(lockoutTimer);
      lockoutTimer = null;
    }
    els.boot.classList.add("is-hidden");
    els.workspace.classList.add("is-hidden");
    els.authShell.classList.remove("is-hidden");
    closeMobileSidebar();

    els.setupForm.classList.toggle("is-hidden", Boolean(initialized));
    els.loginForm.classList.toggle("is-hidden", !initialized);
    els.retryLogoutBtn.classList.toggle("is-hidden", !showRetryLogout);
    els.setupPassword.value = "";
    els.setupPasswordConfirm.value = "";
    els.loginPassword.value = "";
    els.loginSubmitBtn.disabled = false;
    els.loginSubmitBtn.textContent = "登录";

    if (message) {
      showAuthAlert(message, alertType);
    } else {
      clearAuthAlert();
    }

    if (initialized) {
      els.loginPassword.focus();
    } else {
      els.setupPassword.focus();
    }
  }

  function handleUnauthorized(reason) {
    api.setCsrfToken(null);
    chatController?.reset();
    adminController?.reset();
    showAuthView({
      initialized: true,
      message: reason ? `会话已失效（${reason}），请重新登录` : "会话已过期，请重新登录",
      alertType: "error",
      showRetryLogout: false,
    });
  }

  const api = createApiClient({
    fetchImpl,
    onUnauthorized: handleUnauthorized,
  });

  const markdown = markdownRenderer || createMarkdownRenderer({
    doc: targetDoc,
    onCopyCode: (text, btn) => {
      if (navigator.clipboard?.writeText) {
        navigator.clipboard.writeText(text).then(() => {
          btn.textContent = "已复制";
          setTimeout(() => {
            btn.textContent = "复制代码";
          }, 1500);
        }).catch(() => toast("剪贴板复制失败", "error"));
      }
    },
  });

  function switchMode(mode, { adminTab = null } = {}) {
    currentMode = mode === "admin" ? "admin" : "chat";
    const isAdmin = currentMode === "admin";

    els.navChatBtn.classList.toggle("is-active", !isAdmin);
    els.navAdminBtn.classList.toggle("is-active", isAdmin);
    els.chatSidebarSection.classList.toggle("is-hidden", isAdmin);
    els.adminSidebarSection.classList.toggle("is-hidden", !isAdmin);
    els.chatView.classList.toggle("is-hidden", isAdmin);
    els.adminView.classList.toggle("is-hidden", !isAdmin);

    if (isAdmin) {
      if (adminTab) {
        adminController.switchTab(adminTab);
      } else {
        adminController.loadActiveTab();
      }
    } else {
      chatController.refreshModelsAndPool().catch(() => {});
    }
  }

  chatController = chatControllerFactory({
    api,
    markdown,
    toast,
    confirmDialog,
    promptDialog,
    onNavigateAdminAccounts: () => switchMode("admin", { adminTab: "accounts" }),
    onUnauthorized: handleUnauthorized,
    onPoolMetaUpdate: updateSidebarPoolStatus,
    closeMobileSidebar,
    doc: targetDoc,
    fetchImpl,
  });

  adminController = adminControllerFactory({
    api,
    toast,
    confirmDialog,
    onPoolChanged: async () => {
      await Promise.all([
        chatController.refreshModelsAndPool().catch(() => {}),
        chatController.refreshAccountLabels().catch(() => {}),
      ]);
    },
    onPoolMetaUpdate: updateSidebarPoolStatus,
    onTabChange: (tabName) => {
      if (VALID_ADMIN_TABS.has(tabName)) {
        currentAdminTab = tabName;
      }
      if (currentMode === "admin" && tabName) {
        syncHash(`#/admin/${tabName}`);
      }
    },
    closeMobileSidebar,
  });

  if (adminControllerFactory === createAdminController && !adminController?.supportsExtensionPairing) {
    const pairingForm = targetDoc.getElementById("pairing-token-form");
    if (pairingForm && typeof pairingForm.addEventListener === "function") {
      pairingForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const alertBox = targetDoc.getElementById("admin-alert");
        const alertText = targetDoc.getElementById("admin-alert-text");
        if (alertBox && alertText) {
          alertText.textContent = "检测到前端脚本版本不一致，请强制刷新页面后重试。";
          alertBox.classList.remove("is-hidden");
        }
        toast("前端脚本版本不一致，请强制刷新页面后重试", "error");
      });
    }
  }

  async function enterWorkspace() {
    els.boot.classList.add("is-hidden");
    els.authShell.classList.add("is-hidden");
    els.retryLogoutBtn.classList.add("is-hidden");
    els.workspace.classList.remove("is-hidden");

    const adminTab = resolveAdminTabFromHash(targetWin.location.hash);
    if (adminTab) {
      switchMode("admin", { adminTab });
      await chatController.init().catch(() => {});
    } else {
      switchMode("chat");
      await chatController.init();
    }
  }

  async function loadPublicMeta() {
    try {
      const info = await api.get("/api/info", { skipUnauthorizedHook: true });
      const ver = info?.version ? `v${info.version}` : "v0.1.0";
      els.authVersionPill.textContent = ver;
      els.sidebarVersion.textContent = ver;
      els.authLicenseNote.textContent = `${info?.license || "AGPL-3.0"} · 声明文件: ${info?.notices || "THIRD_PARTY_NOTICES.md"}`;
      chatController.applyCapabilities(info);
      adminController.setServiceInfo(info);
    } catch {
      // Non-fatal fallback
    }

    try {
      const health = await api.get("/health", { skipUnauthorizedHook: true });
      if (health?.ready) {
        els.authHealthPill.textContent = "服务与账号池就绪";
        els.authHealthPill.className = "pill pill-ok";
      } else {
        els.authHealthPill.textContent = "管理端在线（池未就绪）";
        els.authHealthPill.className = "pill pill-warn";
      }
      if (health?.pool) {
        updateSidebarPoolStatus(health.pool);
      }
    } catch {
      els.authHealthPill.textContent = "健康检查异常";
      els.authHealthPill.className = "pill pill-danger";
    }
  }

  function startLockoutCountdown(seconds) {
    if (lockoutTimer) clearInterval(lockoutTimer);
    let rem = Math.max(1, Number(seconds) || 1);
    const update = () => {
      if (rem <= 0) {
        clearInterval(lockoutTimer);
        lockoutTimer = null;
        els.loginSubmitBtn.disabled = false;
        els.loginSubmitBtn.textContent = "登录";
        return;
      }
      els.loginSubmitBtn.disabled = true;
      els.loginSubmitBtn.textContent = `已锁定 (${rem}s)`;
      rem -= 1;
    };
    update();
    lockoutTimer = setInterval(update, 1000);
  }

  async function performLogout() {
    els.logoutBtn.disabled = true;
    els.retryLogoutBtn.disabled = true;
    let confirmed = false;
    let failureMsg = "";

    try {
      await api.post("/api/auth/logout", {}, { skipUnauthorizedHook: true });
      confirmed = true;
    } catch (err) {
      if (err && err.status === 401) {
        confirmed = true;
      } else {
        failureMsg = err && err.message ? err.message : "网络请求失败";
      }
    } finally {
      els.logoutBtn.disabled = false;
      els.retryLogoutBtn.disabled = false;
    }

    chatController.reset();
    adminController.reset();

    if (confirmed) {
      api.setCsrfToken(null);
      showAuthView({
        initialized: true,
        message: "您已安全退出登录",
        alertType: "ok",
        showRetryLogout: false,
      });
      return true;
    }

    // Keep in-memory CSRF token only so retry-logout can revoke the server session once network recovers.
    showAuthView({
      initialized: true,
      message: `登出未能确认（${failureMsg}）。服务端会话与浏览器 Cookie 可能仍然有效，请恢复网络后点击「重试退出登录」。`,
      alertType: "error",
      showRetryLogout: true,
    });
    return false;
  }

  function bindGlobalEvents() {
    els.openSidebarBtn.addEventListener("click", openMobileSidebar);
    els.openSidebarAdminBtn.addEventListener("click", openMobileSidebar);
    els.closeSidebarBtn.addEventListener("click", closeMobileSidebar);
    els.mobileBackdrop.addEventListener("click", closeMobileSidebar);

    els.navChatBtn.addEventListener("click", () => {
      syncHash("#/chat");
      switchMode("chat");
    });
    els.navAdminBtn.addEventListener("click", () => {
      switchMode("admin", { adminTab: "dashboard" });
    });
    els.sidebarPoolPill.addEventListener("click", () => {
      switchMode("admin", { adminTab: "accounts" });
      closeMobileSidebar();
    });

    if (typeof targetWin.addEventListener === "function") {
      targetWin.addEventListener("hashchange", () => {
        if (!api.getCsrfToken()) return;
        const adminTab = resolveAdminTabFromHash(targetWin.location.hash);
        if (adminTab) {
          if (currentMode !== "admin" || currentAdminTab !== adminTab) {
            switchMode("admin", { adminTab });
          }
        } else if (String(targetWin.location.hash || "").toLowerCase() === "#/chat" && currentMode !== "chat") {
          switchMode("chat");
        }
      });
    }

    els.toggleLoginPwdBtn.addEventListener("click", () => {
      const hidden = els.loginPassword.type === "password";
      els.loginPassword.type = hidden ? "text" : "password";
      els.toggleLoginPwdBtn.textContent = hidden ? "隐藏" : "显示";
    });

    els.setupForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      clearAuthAlert();
      const pwd = els.setupPassword.value;
      const conf = els.setupPasswordConfirm.value;
      if (pwd.length < 8) {
        showAuthAlert("管理员密码长度不能少于 8 位。");
        return;
      }
      if (pwd !== conf) {
        showAuthAlert("两次输入的密码不一致。");
        return;
      }
      els.setupSubmitBtn.disabled = true;
      try {
        const res = await api.post("/api/auth/setup", { password: pwd }, { skipUnauthorizedHook: true });
        api.setCsrfToken(res.csrf_token);
        els.setupPassword.value = "";
        els.setupPasswordConfirm.value = "";
        await enterWorkspace();
        toast("初始化成功，欢迎使用 Gemini Hub", "ok");
      } catch (err) {
        showAuthAlert(err.message || "初始化失败");
      } finally {
        els.setupSubmitBtn.disabled = false;
      }
    });

    els.loginForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      clearAuthAlert();
      const pwd = els.loginPassword.value;
      if (!pwd) {
        showAuthAlert("请输入管理员密码。");
        return;
      }
      els.loginSubmitBtn.disabled = true;
      try {
        const res = await api.post("/api/auth/login", { password: pwd }, { skipUnauthorizedHook: true });
        api.setCsrfToken(res.csrf_token);
        els.loginPassword.value = "";
        await enterWorkspace();
      } catch (err) {
        if (err.status === 429 && err.retryAfter) {
          startLockoutCountdown(err.retryAfter);
        } else {
          els.loginSubmitBtn.disabled = false;
        }
        showAuthAlert(err.message || "登录失败");
      }
    });

    els.logoutBtn.addEventListener("click", performLogout);
    els.retryLogoutBtn.addEventListener("click", performLogout);
  }

  let eventsBound = false;
  async function start() {
    if (!eventsBound) {
      eventsBound = true;
      bindGlobalEvents();
    }
    await loadPublicMeta();
    try {
      const status = await api.get("/api/auth/status", { skipUnauthorizedHook: true });
      if (status && status.authenticated && status.csrf_token) {
        api.setCsrfToken(status.csrf_token);
        await enterWorkspace();
      } else {
        showAuthView({ initialized: Boolean(status?.initialized) });
      }
    } catch (err) {
      showAuthView({ initialized: true, message: `无法连接认证服务：${err.message || "请刷新重试"}` });
    }
  }

  if (autoStart) {
    start();
  }

  return {
    start,
    performLogout,
    api,
    chatController,
    adminController,
  };
}

if (typeof document !== "undefined") {
  bootstrapApp();
}
