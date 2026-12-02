import { formatTimestamp, poolReasonText } from "./chat.js";

const STATUS_META = {
  healthy: { label: "健康", cls: "pill-ok" },
  unknown: { label: "未探测", cls: "pill-neutral" },
  disabled: { label: "已禁用", cls: "pill-neutral" },
  degraded: { label: "降级", cls: "pill-warn" },
  blocked: { label: "限流冷却", cls: "pill-warn" },
  quota_exhausted: { label: "配额耗尽", cls: "pill-danger" },
  auth_error: { label: "认证失效", cls: "pill-danger" },
  error: { label: "异常", cls: "pill-danger" },
};

const TAB_TITLES = {
  dashboard: "运行仪表盘",
  accounts: "账号池管理",
  keys: "API 密钥管理",
  logs: "脱敏请求日志",
  settings: "系统设置与能力说明",
};

function makeKpiCard(label, value, sub = "") {
  const card = document.createElement("div");
  card.className = "kpi-card";

  const l = document.createElement("div");
  l.className = "kpi-label";
  l.textContent = label;

  const v = document.createElement("div");
  v.className = "kpi-value";
  v.textContent = String(value);

  card.append(l, v);
  if (sub) {
    const s = document.createElement("div");
    s.className = "kpi-sub";
    s.textContent = sub;
    card.appendChild(s);
  }
  return card;
}

function makeStatusPill(statusText) {
  const meta = STATUS_META[statusText] || { label: statusText || "未知", cls: "pill-neutral" };
  const pill = document.createElement("span");
  pill.className = `pill ${meta.cls}`;
  pill.textContent = meta.label;
  return pill;
}

export function createAdminController({
  api,
  toast,
  confirmDialog,
  onPoolChanged,
  onPoolMetaUpdate,
  onTabChange = null,
  closeMobileSidebar,
}) {
  const els = {
    pageTitle: document.getElementById("admin-page-title"),
    refreshBtn: document.getElementById("admin-refresh-btn"),
    adminAlert: document.getElementById("admin-alert"),
    adminAlertText: document.getElementById("admin-alert-text"),
    dismissAdminAlertBtn: document.getElementById("dismiss-admin-alert-btn"),
    sideLinks: Array.from(document.querySelectorAll("#admin-side-links [data-admin-tab]")),
    mobileTabs: Array.from(document.querySelectorAll("#admin-mobile-tabs [data-admin-tab]")),
    panels: {
      dashboard: document.getElementById("tab-dashboard"),
      accounts: document.getElementById("tab-accounts"),
      keys: document.getElementById("tab-keys"),
      logs: document.getElementById("tab-logs"),
      settings: document.getElementById("tab-settings"),
    },
    // Dashboard
    poolKpis: document.getElementById("dashboard-pool-kpis"),
    reqKpis: document.getElementById("dashboard-request-kpis"),
    keysSummary: document.getElementById("dashboard-keys-summary"),
    dashAccountsTbody: document.getElementById("dashboard-accounts-tbody"),
    dashGotoAccountsBtn: document.getElementById("dashboard-goto-accounts"),
    // Accounts
    addAccountBtn: document.getElementById("add-account-btn"),
    accountsList: document.getElementById("accounts-list"),
    // Extension Pairing
    pairingTokenForm: document.getElementById("pairing-token-form"),
    pairingAccountSelect: document.getElementById("pairing-account-select"),
    pairingLabelInput: document.getElementById("pairing-label-input"),
    createPairingTokenBtn: document.getElementById("create-pairing-token-btn"),
    oneTimePairingBanner: document.getElementById("one-time-pairing-banner"),
    oneTimePairingMeta: document.getElementById("one-time-pairing-meta"),
    pairingServiceUrl: document.getElementById("pairing-service-url"),
    copyPairingUrlBtn: document.getElementById("copy-pairing-url-btn"),
    oneTimePairingToken: document.getElementById("one-time-pairing-token"),
    copyPairingTokenBtn: document.getElementById("copy-pairing-token-btn"),
    dismissPairingTokenBtn: document.getElementById("dismiss-pairing-token-btn"),
    pairingTokensWrap: document.getElementById("pairing-tokens-wrap"),
    pairingTokensTbody: document.getElementById("pairing-tokens-tbody"),
    // Account Modal
    accountModal: document.getElementById("account-modal"),
    accountModalTitle: document.getElementById("account-modal-title"),
    closeAccountModalBtn: document.getElementById("close-account-modal-btn"),
    cancelAccountModalBtn: document.getElementById("cancel-account-modal-btn"),
    accountForm: document.getElementById("account-form"),
    accountFormError: document.getElementById("account-form-error"),
    accId: document.getElementById("acc-id"),
    accLabel: document.getElementById("acc-label"),
    cookieModeRadios: Array.from(document.querySelectorAll('input[name="cookie-mode"]')),
    accCookieEditHint: document.getElementById("acc-cookie-edit-hint"),
    cookiePairFields: document.getElementById("cookie-pair-fields"),
    cookieHeaderField: document.getElementById("cookie-header-field"),
    accPsid: document.getElementById("acc-psid"),
    accPsidts: document.getElementById("acc-psidts"),
    accCookiesRaw: document.getElementById("acc-cookies-raw"),
    accProxy: document.getElementById("acc-proxy"),
    accClearProxyWrap: document.getElementById("acc-clear-proxy-wrap"),
    accClearProxy: document.getElementById("acc-clear-proxy"),
    accImpersonate: document.getElementById("acc-impersonate"),
    accWeight: document.getElementById("acc-weight"),
    accConcurrency: document.getElementById("acc-concurrency"),
    accEnabled: document.getElementById("acc-enabled"),
    saveAccountBtn: document.getElementById("save-account-btn"),
    // Keys
    oneTimeKeyBanner: document.getElementById("one-time-key-banner"),
    oneTimeKeyValue: document.getElementById("one-time-key-value"),
    copyOneTimeKeyBtn: document.getElementById("copy-one-time-key-btn"),
    dismissOneTimeKeyBtn: document.getElementById("dismiss-one-time-key-btn"),
    createKeyForm: document.getElementById("create-key-form"),
    newKeyName: document.getElementById("new-key-name"),
    scopeChat: document.getElementById("scope-chat"),
    scopeModels: document.getElementById("scope-models"),
    keysTbody: document.getElementById("keys-tbody"),
    // Logs
    logsLimitSelect: document.getElementById("logs-limit-select"),
    logsPrevBtn: document.getElementById("logs-prev-btn"),
    logsNextBtn: document.getElementById("logs-next-btn"),
    logsPageLabel: document.getElementById("logs-page-label"),
    logsTbody: document.getElementById("logs-tbody"),
    // Settings & Password & Info
    settingsForm: document.getElementById("runtime-settings-form"),
    settingDefaultModel: document.getElementById("setting-default-model"),
    settingAccountTimeout: document.getElementById("setting-account-timeout"),
    settingCooldownBase: document.getElementById("setting-cooldown-base"),
    settingCooldownMax: document.getElementById("setting-cooldown-max"),
    settingCooldownAuth: document.getElementById("setting-cooldown-auth"),
    settingCooldownQuota: document.getElementById("setting-cooldown-quota"),
    settingDegradeAfter: document.getElementById("setting-degrade-after"),
    settingMaxFailover: document.getElementById("setting-max-failover"),
    settingStrictAffinity: document.getElementById("setting-strict-affinity"),
    changePasswordForm: document.getElementById("change-password-form"),
    cpCurrent: document.getElementById("cp-current"),
    cpNew: document.getElementById("cp-new"),
    cpConfirm: document.getElementById("cp-confirm"),
    serviceInfoGrid: document.getElementById("service-info-grid"),
  };

  const state = {
    activeTab: "dashboard",
    editingAccountId: null,
    creatingPairingToken: false,
    logsOffset: 0,
    logsLimit: 50,
    lastLogsCount: 0,
    serviceInfo: null,
  };

  function showAdminError(msg) {
    els.adminAlertText.textContent = msg || "管理请求失败";
    els.adminAlert.classList.remove("is-hidden");
  }

  function clearAdminError() {
    els.adminAlert.classList.add("is-hidden");
    els.adminAlertText.textContent = "";
  }

  function clearOneTimeKey() {
    els.oneTimeKeyValue.textContent = "";
    els.oneTimeKeyBanner.classList.add("is-hidden");
  }

  function clearOneTimePairingToken() {
    els.oneTimePairingToken.textContent = "";
    els.pairingServiceUrl.textContent = "";
    els.oneTimePairingMeta.textContent = "";
    els.oneTimePairingBanner.classList.add("is-hidden");
  }

  function syncPairingModeUI() {
    const boundId = els.pairingAccountSelect.value.trim();
    els.pairingLabelInput.disabled = Boolean(boundId);
    if (boundId) {
      els.pairingLabelInput.value = "";
      els.pairingLabelInput.placeholder = "刷新模式将保留账号原有名称与配置";
    } else {
      els.pairingLabelInput.placeholder = "例如：主账号 A";
    }
  }

  function renderPairingAccountOptions(accounts) {
    const prevValue = els.pairingAccountSelect.value || "";
    els.pairingAccountSelect.textContent = "";
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = "新建账号（默认禁用，需探测后手动启用）";
    els.pairingAccountSelect.appendChild(defOpt);

    for (const acc of accounts || []) {
      const opt = document.createElement("option");
      opt.value = acc.id;
      opt.textContent = `刷新已有账号：${acc.label} (${acc.id})`;
      els.pairingAccountSelect.appendChild(opt);
    }

    if (prevValue && (accounts || []).some((a) => a.id === prevValue)) {
      els.pairingAccountSelect.value = prevValue;
    } else {
      els.pairingAccountSelect.value = "";
    }
    syncPairingModeUI();
  }

  function renderPairingTokens(tokens) {
    els.pairingTokensTbody.textContent = "";
    if (!tokens || tokens.length === 0) {
      els.pairingTokensWrap.classList.add("is-hidden");
      return;
    }
    els.pairingTokensWrap.classList.remove("is-hidden");
    for (const tok of tokens) {
      const tr = document.createElement("tr");

      const tdId = document.createElement("td");
      const codeEl = document.createElement("code");
      codeEl.className = "mono-code";
      codeEl.textContent = tok.id;
      tdId.appendChild(codeEl);

      const tdMode = document.createElement("td");
      tdMode.textContent = tok.account_id
        ? `刷新账号 (${tok.account_id})`
        : "新建禁用账号";

      const tdLabel = document.createElement("td");
      tdLabel.textContent = tok.label || "-";

      const tdExp = document.createElement("td");
      tdExp.textContent = formatTimestamp(tok.expires_at);

      const tdOps = document.createElement("td");
      const revBtn = document.createElement("button");
      revBtn.type = "button";
      revBtn.className = "btn btn-danger-ghost btn-xs";
      revBtn.textContent = "作废";
      revBtn.addEventListener("click", async () => {
        try {
          await api.del(`/api/admin/extension/pairing-tokens/${encodeURIComponent(tok.id)}`);
          toast("配对令牌已作废", "ok");
          await loadAccounts();
        } catch (err) {
          toast(err.message || "作废配对令牌失败", "error");
        }
      });
      tdOps.appendChild(revBtn);

      tr.append(tdId, tdMode, tdLabel, tdExp, tdOps);
      els.pairingTokensTbody.appendChild(tr);
    }
  }

  function setServiceInfo(info) {
    state.serviceInfo = info;
    renderServiceInfo();
  }

  function renderServiceInfo() {
    els.serviceInfoGrid.textContent = "";
    const info = state.serviceInfo;
    if (!info) return;

    const caps = info.capabilities || {};
    const items = [
      ["服务名称", info.name || "Gemini Hub"],
      ["服务版本", info.version || "-"],
      ["开源许可", info.license || "-"],
      ["第三方声明", info.notices || "THIRD_PARTY_NOTICES.md"],
      ["流式输出 (streaming)", caps.streaming ? "已启用" : "已禁用"],
      [
        "附件上传 (attachments)",
        caps.attachments ? "已启用" : "已禁用（当前未暴露多媒体上传端点）",
      ],
      [
        "图像生成 (image_generation)",
        caps.image_generation ? "已启用" : "已禁用（首版不提供存根或生图入口）",
      ],
      ["前端安全依赖", "marked@18.4.0 (MIT) + DOMPurify@3.5.1 (MPL-2.0 / Apache-2.0) 本地托管"],
    ];

    for (const [k, v] of items) {
      const box = document.createElement("div");
      box.className = "account-kv-item";
      const kEl = document.createElement("span");
      kEl.className = "kv-k";
      kEl.textContent = k;
      const vEl = document.createElement("span");
      vEl.className = "kv-v";
      vEl.textContent = String(v);
      box.append(kEl, vEl);
      els.serviceInfoGrid.appendChild(box);
    }
  }

  function renderDashboard(data) {
    const pool = data.pool || {};
    const metrics = data.metrics || {};
    const keys = data.api_keys || {};
    const accounts = Array.isArray(data.accounts) ? data.accounts : [];

    if (typeof onPoolMetaUpdate === "function") {
      onPoolMetaUpdate(pool);
    }

    els.poolKpis.textContent = "";
    els.poolKpis.append(
      makeKpiCard("调度池状态", pool.ready ? "就绪" : "未就绪", pool.ready ? "可正常提供对话" : poolReasonText(pool.reason)),
      makeKpiCard("总账号 / 已启用", `${pool.total ?? 0} / ${pool.enabled ?? 0}`),
      makeKpiCard("健康可用", pool.healthy ?? 0, `认证失效: ${pool.auth_errors ?? 0}`),
      makeKpiCard("冷却中 / 排空中", `${pool.cooling_down ?? 0} / ${pool.draining ?? 0}`),
      makeKpiCard("当前并发 (inflight)", pool.inflight ?? 0)
    );

    els.keysSummary.textContent = `有效 API Keys: ${keys.active ?? 0} / ${keys.total ?? 0}`;

    els.reqKpis.textContent = "";
    els.reqKpis.append(
      makeKpiCard(`${metrics.window_hours ?? 24}h 总请求`, metrics.total ?? 0),
      makeKpiCard("成功 (ok)", metrics.ok ?? 0),
      makeKpiCard("错误 (error)", metrics.error ?? 0),
      makeKpiCard("已取消 (cancelled)", metrics.cancelled ?? 0),
      makeKpiCard("池耗尽 (exhausted)", metrics.exhausted ?? 0),
      makeKpiCard("平均延迟", `${metrics.avg_latency_ms ?? 0} ms`)
    );

    els.dashAccountsTbody.textContent = "";
    if (accounts.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "muted-xs";
      td.textContent = "尚未配置账号，请前往「账号池管理」添加。";
      tr.appendChild(td);
      els.dashAccountsTbody.appendChild(tr);
      return;
    }

    for (const acc of accounts) {
      const tr = document.createElement("tr");

      const tdName = document.createElement("td");
      const nameDiv = document.createElement("div");
      nameDiv.textContent = acc.label;
      const idDiv = document.createElement("div");
      idDiv.className = "account-id";
      idDiv.textContent = acc.id;
      tdName.append(nameDiv, idDiv);

      const tdStatus = document.createElement("td");
      tdStatus.appendChild(makeStatusPill(acc.status));
      if (acc.draining) {
        const dr = document.createElement("span");
        dr.className = "pill pill-warn";
        dr.textContent = "排空中";
        tdStatus.append(" ", dr);
      }

      const tdCap = document.createElement("td");
      tdCap.textContent = `权重 ${acc.weight} · 并发 ${acc.inflight}/${acc.max_concurrency}`;

      const tdStats = document.createElement("td");
      tdStats.textContent = `${acc.success_count} / ${acc.failure_count}`;

      const tdCool = document.createElement("td");
      tdCool.textContent = acc.cooldown_remaining_s > 0 ? `${Math.ceil(acc.cooldown_remaining_s)}s` : "-";

      const tdModels = document.createElement("td");
      tdModels.textContent = String((acc.available_models || []).length);

      const tdErr = document.createElement("td");
      tdErr.className = "muted-xs";
      tdErr.textContent = acc.last_error || "-";

      tr.append(tdName, tdStatus, tdCap, tdStats, tdCool, tdModels, tdErr);
      els.dashAccountsTbody.appendChild(tr);
    }
  }

  function renderAccounts(accounts) {
    els.accountsList.textContent = "";
    if (!accounts || accounts.length === 0) {
      const empty = document.createElement("div");
      empty.className = "card muted";
      empty.textContent = "暂无已配置账号。点击右上角「+ 添加账号」导入您本人授权的 Gemini Cookie。";
      els.accountsList.appendChild(empty);
      return;
    }

    for (const acc of accounts) {
      const card = document.createElement("article");
      card.className = "account-card";

      const head = document.createElement("div");
      head.className = "account-card-head";

      const titleBox = document.createElement("div");
      const title = document.createElement("div");
      title.className = "account-title";
      title.textContent = acc.label;
      const idEl = document.createElement("div");
      idEl.className = "account-id";
      idEl.textContent = acc.id;
      titleBox.append(title, idEl);

      const statusBox = document.createElement("div");
      statusBox.appendChild(makeStatusPill(acc.status));
      if (acc.draining) {
        const dr = document.createElement("span");
        dr.className = "pill pill-warn";
        dr.textContent = "排空中";
        statusBox.append(" ", dr);
      }
      head.append(titleBox, statusBox);

      const kv = document.createElement("div");
      kv.className = "account-kv";
      const pairs = [
        ["Cookie 摘要", acc.cookie_preview || "-"],
        ["指纹 Hash", acc.cookie_fingerprint || "-"],
        ["代理（已脱敏）", acc.proxy_masked || "直连"],
        ["Impersonate", acc.impersonate || "默认"],
        ["权重 / 并发", `${acc.weight} / (${acc.inflight}/${acc.max_concurrency})`],
        ["成功 / 失败", `${acc.success_count} / ${acc.failure_count}（连败 ${acc.consecutive_failures}）`],
        ["冷却剩余", acc.cooldown_remaining_s > 0 ? `${Math.ceil(acc.cooldown_remaining_s)} 秒` : "无"],
        ["最近探测", acc.last_probed_at ? formatTimestamp(acc.last_probed_at) : "从未探测"],
      ];
      for (const [k, v] of pairs) {
        const item = document.createElement("div");
        item.className = "account-kv-item";
        const kSpan = document.createElement("span");
        kSpan.className = "kv-k";
        kSpan.textContent = k;
        const vSpan = document.createElement("span");
        vSpan.className = "kv-v";
        vSpan.textContent = String(v);
        item.append(kSpan, vSpan);
        kv.appendChild(item);
      }

      card.append(head, kv);

      if (Array.isArray(acc.available_models) && acc.available_models.length > 0) {
        const chips = document.createElement("div");
        chips.className = "models-chips";
        for (const m of acc.available_models) {
          const chip = document.createElement("span");
          chip.className = "pill pill-info";
          chip.textContent = m;
          chips.appendChild(chip);
        }
        card.appendChild(chips);
      }

      if (acc.last_error) {
        const errBox = document.createElement("div");
        errBox.className = "alert alert-error";
        errBox.textContent = `最近错误：${acc.last_error}`;
        card.appendChild(errBox);
      }

      const actions = document.createElement("div");
      actions.className = "card-actions";

      const probeBtn = document.createElement("button");
      probeBtn.type = "button";
      probeBtn.className = "btn btn-primary btn-sm";
      probeBtn.textContent = "探测";
      probeBtn.addEventListener("click", async () => {
        probeBtn.disabled = true;
        probeBtn.textContent = "探测中...";
        try {
          const res = await api.post(`/api/admin/accounts/${encodeURIComponent(acc.id)}/probe`, {});
          const p = res.probe || {};
          if (p.healthy) {
            toast(`账号「${acc.label}」探测健康，发现 ${(p.models || []).length} 个模型`, "ok");
          } else {
            toast(`账号「${acc.label}」探测异常：${p.error_message || p.status_label}`, "error");
          }
          await refreshAccountsAndNotify();
        } catch (err) {
          toast(err.message || "探测失败", "error");
        } finally {
          probeBtn.disabled = false;
          probeBtn.textContent = "探测";
        }
      });

      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "btn btn-ghost btn-sm";
      toggleBtn.textContent = acc.enabled ? "禁用" : "启用";
      toggleBtn.addEventListener("click", async () => {
        try {
          await api.patch(`/api/admin/accounts/${encodeURIComponent(acc.id)}`, {
            enabled: !acc.enabled,
          });
          toast(acc.enabled ? "账号已禁用（如仍有请求将排空后关闭）" : "账号已启用", "ok");
          await refreshAccountsAndNotify();
        } catch (err) {
          toast(err.message || "操作失败", "error");
        }
      });

      const clearCdBtn = document.createElement("button");
      clearCdBtn.type = "button";
      clearCdBtn.className = "btn btn-ghost btn-sm";
      clearCdBtn.textContent = "清冷却";
      clearCdBtn.addEventListener("click", async () => {
        try {
          await api.post(`/api/admin/accounts/${encodeURIComponent(acc.id)}/cooldown/clear`, {});
          toast("已清除账号冷却状态", "ok");
          await refreshAccountsAndNotify();
        } catch (err) {
          toast(err.message || "清除冷却失败", "error");
        }
      });

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn btn-ghost btn-sm";
      editBtn.textContent = "编辑";
      editBtn.addEventListener("click", () => openAccountModal(acc));

      const refreshExtBtn = document.createElement("button");
      refreshExtBtn.type = "button";
      refreshExtBtn.className = "btn btn-ghost btn-sm";
      refreshExtBtn.textContent = "配对刷新";
      refreshExtBtn.addEventListener("click", () => {
        els.pairingAccountSelect.value = acc.id;
        syncPairingModeUI();
        els.createPairingTokenBtn.focus();
        toast(`已选择账号「${acc.label}」，请点击「生成一次性配对令牌」`, "info");
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger-ghost btn-sm";
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", async () => {
        const ok = await confirmDialog({
          title: "删除账号",
          message: `确定删除账号「${acc.label}」(${acc.id})？正在进行的请求将在排空后关闭连接。`,
          confirmText: "确认删除",
          danger: true,
        });
        if (!ok) return;
        try {
          await api.del(`/api/admin/accounts/${encodeURIComponent(acc.id)}`);
          toast("账号已删除", "ok");
          await refreshAccountsAndNotify();
        } catch (err) {
          toast(err.message || "删除失败", "error");
        }
      });

      actions.append(probeBtn, toggleBtn, clearCdBtn, editBtn, refreshExtBtn, delBtn);
      card.appendChild(actions);
      els.accountsList.appendChild(card);
    }
  }

  function updateCookieModeUI() {
    const mode = els.cookieModeRadios.find((r) => r.checked)?.value || "pair";
    els.cookiePairFields.classList.toggle("is-hidden", mode !== "pair");
    els.cookieHeaderField.classList.toggle("is-hidden", mode !== "header");
  }

  function openAccountModal(existingAcc = null) {
    els.accountFormError.classList.add("is-hidden");
    els.accountFormError.textContent = "";
    els.accPsid.value = "";
    els.accPsidts.value = "";
    els.accCookiesRaw.value = "";

    if (existingAcc) {
      state.editingAccountId = existingAcc.id;
      els.accountModalTitle.textContent = `编辑账号：${existingAcc.label}`;
      els.accId.value = existingAcc.id;
      els.accId.disabled = true;
      els.accLabel.value = existingAcc.label || "";
      const hasProxy = Boolean(existingAcc.proxy_masked);
      const isMaskedProxy = Boolean(existingAcc.proxy_masked && existingAcc.proxy_masked.includes("***"));
      els.accProxy.value = hasProxy && !isMaskedProxy ? existingAcc.proxy_masked : "";
      els.accProxy.placeholder = isMaskedProxy
        ? `当前已加密保存: ${existingAcc.proxy_masked}（留空保持不变）`
        : "http://127.0.0.1:7890";
      els.accClearProxy.checked = false;
      els.accClearProxyWrap.classList.toggle("is-hidden", !hasProxy);
      els.accImpersonate.value = existingAcc.impersonate || "";
      els.accWeight.value = String(existingAcc.weight ?? 1);
      els.accConcurrency.value = String(existingAcc.max_concurrency ?? 1);
      els.accEnabled.checked = Boolean(existingAcc.enabled);
      els.accCookieEditHint.classList.remove("is-hidden");
    } else {
      state.editingAccountId = null;
      els.accountModalTitle.textContent = "添加账号";
      els.accId.value = "";
      els.accId.disabled = false;
      els.accLabel.value = "";
      els.accProxy.value = "";
      els.accProxy.placeholder = "http://127.0.0.1:7890";
      els.accClearProxy.checked = false;
      els.accClearProxyWrap.classList.add("is-hidden");
      els.accImpersonate.value = "";
      els.accWeight.value = "1";
      els.accConcurrency.value = "1";
      els.accEnabled.checked = true;
      els.accCookieEditHint.classList.add("is-hidden");
    }

    updateCookieModeUI();
    els.accountModal.classList.remove("is-hidden");
    els.accLabel.focus();
  }

  function closeAccountModal() {
    els.accPsid.value = "";
    els.accPsidts.value = "";
    els.accCookiesRaw.value = "";
    els.accountModal.classList.add("is-hidden");
  }

  async function submitAccountForm(e) {
    e.preventDefault();
    els.accountFormError.classList.add("is-hidden");

    const label = els.accLabel.value.trim();
    if (!label) {
      els.accountFormError.textContent = "请填写显示名称";
      els.accountFormError.classList.remove("is-hidden");
      return;
    }

    const mode = els.cookieModeRadios.find((r) => r.checked)?.value || "pair";
    const psid = els.accPsid.value.trim();
    const psidts = els.accPsidts.value.trim();
    const rawCookies = els.accCookiesRaw.value.trim();
    const hasCookieInput = mode === "pair" ? Boolean(psid || psidts) : Boolean(rawCookies);

    if (!state.editingAccountId && !hasCookieInput) {
      els.accountFormError.textContent = "新增账号必须提供 __Secure-1PSID 或完整 Cookie Header";
      els.accountFormError.classList.remove("is-hidden");
      return;
    }

    const body = {
      label,
      weight: Number(els.accWeight.value) || 1,
      max_concurrency: Number(els.accConcurrency.value) || 1,
      enabled: Boolean(els.accEnabled.checked),
      impersonate: els.accImpersonate.value.trim() || null,
    };

    const proxyVal = els.accProxy.value.trim();
    if (!state.editingAccountId) {
      if (els.accId.value.trim()) {
        body.id = els.accId.value.trim();
      }
      if (proxyVal) {
        body.proxy = proxyVal;
      }
    } else if (els.accClearProxy.checked) {
      body.proxy = null;
    } else if (proxyVal) {
      body.proxy = proxyVal;
    } else if (!els.accProxy.placeholder.includes("已加密保存")) {
      body.proxy = null;
    }

    if (hasCookieInput) {
      if (mode === "pair") {
        if (!psid) {
          els.accountFormError.textContent = "请填写 __Secure-1PSID";
          els.accountFormError.classList.remove("is-hidden");
          return;
        }
        body.secure_1psid = psid;
        if (psidts) {
          body.secure_1psidts = psidts;
        }
      } else {
        body.cookies = rawCookies;
      }
    }

    els.saveAccountBtn.disabled = true;
    try {
      if (state.editingAccountId) {
        await api.patch(`/api/admin/accounts/${encodeURIComponent(state.editingAccountId)}`, body);
        toast("账号配置已更新", "ok");
      } else {
        await api.post("/api/admin/accounts", body);
        toast("账号已添加，建议立即点击「探测」检查连通性与模型列表", "ok");
      }
      closeAccountModal();
      await refreshAccountsAndNotify();
    } catch (err) {
      els.accountFormError.textContent = err.message || "保存失败";
      els.accountFormError.classList.remove("is-hidden");
    } finally {
      els.saveAccountBtn.disabled = false;
    }
  }

  function renderKeys(keys) {
    els.keysTbody.textContent = "";
    if (!keys || keys.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "muted-xs";
      td.textContent = "尚未创建任何 API Key。";
      tr.appendChild(td);
      els.keysTbody.appendChild(tr);
      return;
    }

    for (const k of keys) {
      const tr = document.createElement("tr");

      const tdName = document.createElement("td");
      tdName.textContent = k.name;

      const tdPrefix = document.createElement("td");
      const codeEl = document.createElement("code");
      codeEl.className = "mono-code";
      codeEl.textContent = k.key_prefix;
      tdPrefix.appendChild(codeEl);

      const tdScopes = document.createElement("td");
      tdScopes.textContent = (k.scopes || []).join(", ");

      const tdStatus = document.createElement("td");
      const pill = document.createElement("span");
      pill.className = `pill ${k.active ? "pill-ok" : "pill-danger"}`;
      pill.textContent = k.active ? "有效" : "已撤销";
      tdStatus.appendChild(pill);

      const tdUsed = document.createElement("td");
      tdUsed.textContent = k.last_used_at ? formatTimestamp(k.last_used_at) : "未使用";

      const tdCreated = document.createElement("td");
      tdCreated.textContent = formatTimestamp(k.created_at);

      const tdOps = document.createElement("td");
      if (k.active) {
        const revokeBtn = document.createElement("button");
        revokeBtn.type = "button";
        revokeBtn.className = "btn btn-danger-ghost btn-xs";
        revokeBtn.textContent = "撤销";
        revokeBtn.addEventListener("click", async () => {
          const ok = await confirmDialog({
            title: "撤销 API 密钥",
            message: `确定撤销密钥「${k.name}」(${k.key_prefix})？撤销后将立即失效且不可恢复。`,
            confirmText: "确认撤销",
            danger: true,
          });
          if (!ok) return;
          try {
            await api.post(`/api/admin/keys/${encodeURIComponent(k.id)}/revoke`, {});
            toast("API Key 已撤销", "ok");
            await loadKeys();
          } catch (err) {
            toast(err.message || "撤销失败", "error");
          }
        });
        tdOps.appendChild(revokeBtn);
      } else {
        const revSpan = document.createElement("span");
        revSpan.className = "muted-xs";
        revSpan.textContent = k.revoked_at ? `已于 ${formatTimestamp(k.revoked_at)} 撤销` : "已撤销";
        tdOps.appendChild(revSpan);
      }

      tr.append(tdName, tdPrefix, tdScopes, tdStatus, tdUsed, tdCreated, tdOps);
      els.keysTbody.appendChild(tr);
    }
  }

  function renderLogs(data) {
    const logs = Array.isArray(data.logs) ? data.logs : [];
    state.lastLogsCount = logs.length;
    const page = Math.floor(state.logsOffset / state.logsLimit) + 1;
    els.logsPageLabel.textContent = `第 ${page} 页（本页 ${logs.length} 条）`;
    els.logsPrevBtn.disabled = state.logsOffset <= 0;
    els.logsNextBtn.disabled = logs.length < state.logsLimit;

    els.logsTbody.textContent = "";
    if (logs.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "muted-xs";
      td.textContent = "暂无请求日志。";
      tr.appendChild(td);
      els.logsTbody.appendChild(tr);
      return;
    }

    for (const log of logs) {
      const tr = document.createElement("tr");

      const tdTime = document.createElement("td");
      tdTime.textContent = formatTimestamp(log.created_at);

      const tdSurface = document.createElement("td");
      tdSurface.textContent = `${log.surface}${log.stream ? " (SSE)" : ""}`;

      const tdOutcome = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = `pill ${
        log.outcome === "ok"
          ? "pill-ok"
          : log.outcome === "cancelled"
          ? "pill-warn"
          : "pill-danger"
      }`;
      badge.textContent = `${log.outcome} · ${log.status_code}`;
      tdOutcome.appendChild(badge);

      const tdModel = document.createElement("td");
      tdModel.textContent = log.model || "-";

      const tdAcc = document.createElement("td");
      tdAcc.textContent = log.account_id || "-";

      const tdChars = document.createElement("td");
      tdChars.textContent = `${log.prompt_chars ?? 0} / ${log.response_chars ?? 0}`;

      const tdLat = document.createElement("td");
      tdLat.textContent = `${log.latency_ms ?? 0} ms`;

      const tdErr = document.createElement("td");
      tdErr.className = "muted-xs";
      tdErr.textContent = [log.error_code, log.error_summary].filter(Boolean).join(": ") || "-";

      tr.append(tdTime, tdSurface, tdOutcome, tdModel, tdAcc, tdChars, tdLat, tdErr);
      els.logsTbody.appendChild(tr);
    }
  }

  function populateSettingsForm(settings) {
    const s = settings || {};
    els.settingDefaultModel.value = s.default_model || "";
    els.settingAccountTimeout.value = String(s.account_timeout_s ?? 45);
    els.settingCooldownBase.value = String(s.cooldown_base_s ?? 15);
    els.settingCooldownMax.value = String(s.cooldown_max_s ?? 300);
    els.settingCooldownAuth.value = String(s.cooldown_auth_s ?? 1800);
    els.settingCooldownQuota.value = String(s.cooldown_quota_s ?? 600);
    els.settingDegradeAfter.value = String(s.degrade_after ?? 3);
    els.settingMaxFailover.value = String(s.max_failover_attempts ?? 3);
    els.settingStrictAffinity.checked = Boolean(s.strict_affinity ?? true);
  }

  async function loadDashboard() {
    const data = await api.get("/api/admin/dashboard");
    renderDashboard(data);
  }

  async function loadAccounts() {
    const [accData, tokData] = await Promise.all([
      api.get("/api/admin/accounts"),
      api.get("/api/admin/extension/pairing-tokens").catch(() => ({ tokens: [] })),
    ]);
    const accounts = accData.accounts || [];
    renderPairingAccountOptions(accounts);
    renderPairingTokens(tokData.tokens || []);
    renderAccounts(accounts);
  }

  async function loadKeys() {
    const data = await api.get("/api/admin/keys");
    renderKeys(data.keys || []);
  }

  async function loadLogs() {
    const data = await api.get(
      `/api/admin/logs?limit=${encodeURIComponent(state.logsLimit)}&offset=${encodeURIComponent(state.logsOffset)}`
    );
    renderLogs(data);
  }

  async function loadSettings() {
    const data = await api.get("/api/admin/settings");
    populateSettingsForm(data.settings || {});
    renderServiceInfo();
  }

  async function refreshAccountsAndNotify() {
    await Promise.all([loadAccounts(), loadDashboard().catch(() => {})]);
    if (typeof onPoolChanged === "function") {
      await onPoolChanged();
    }
  }

  async function loadActiveTab() {
    clearAdminError();
    try {
      switch (state.activeTab) {
        case "dashboard":
          await loadDashboard();
          break;
        case "accounts":
          await loadAccounts();
          break;
        case "keys":
          await loadKeys();
          break;
        case "logs":
          await loadLogs();
          break;
        case "settings":
          await loadSettings();
          break;
        default:
          break;
      }
    } catch (err) {
      showAdminError(err.message || "加载数据失败");
    }
  }

  function switchTab(tabName) {
    if (!els.panels[tabName]) return;
    state.activeTab = tabName;
    els.pageTitle.textContent = TAB_TITLES[tabName] || "管理后台";

    for (const [key, panel] of Object.entries(els.panels)) {
      panel.classList.toggle("is-hidden", key !== tabName);
    }
    for (const btn of [...els.sideLinks, ...els.mobileTabs]) {
      btn.classList.toggle("is-active", btn.dataset.adminTab === tabName);
    }
    if (typeof onTabChange === "function") {
      onTabChange(tabName);
    }
    if (typeof closeMobileSidebar === "function") {
      closeMobileSidebar();
    }
    return loadActiveTab();
  }

  async function handleCreatePairingTokenSubmit(e) {
    e.preventDefault();
    if (state.creatingPairingToken) return;

    clearAdminError();
    const accountId = els.pairingAccountSelect.value.trim() || null;
    const label = accountId ? null : (els.pairingLabelInput.value.trim() || null);
    state.creatingPairingToken = true;
    els.createPairingTokenBtn.disabled = true;

    let created = false;
    try {
      const res = await api.post("/api/admin/extension/pairing-tokens", {
        account_id: accountId,
        label,
      });
      if (!res || typeof res.pairing_token !== "string" || !res.pairing_token) {
        throw new Error("服务端未返回有效配对令牌");
      }
      const tok = res.token || {};
      const origin =
        typeof globalThis.window !== "undefined" &&
        globalThis.window.location &&
        globalThis.window.location.origin
          ? globalThis.window.location.origin
          : "";
      els.pairingServiceUrl.textContent = origin;
      els.oneTimePairingToken.textContent = res.pairing_token;
      const modeDesc = tok.account_id
        ? `模式：刷新已有账号 ${tok.account_id}（保留原有配置）`
        : "模式：导入为新账号（默认禁用，导入后请先探测再手动启用）";
      const expDesc = tok.expires_at ? ` · 有效期至 ${formatTimestamp(tok.expires_at)}` : "";
      els.oneTimePairingMeta.textContent = `${modeDesc}${expDesc}`;
      els.oneTimePairingBanner.classList.remove("is-hidden");
      if (!accountId) {
        els.pairingLabelInput.value = "";
      }
      created = true;
      toast("一次性配对令牌已生成（5 分钟有效）", "ok");
    } catch (err) {
      const msg = err?.message || "生成配对令牌失败";
      showAdminError(msg);
      toast(msg, "error");
    } finally {
      state.creatingPairingToken = false;
      els.createPairingTokenBtn.disabled = false;
    }

    if (created) {
      await loadAccounts().catch((refreshErr) => {
        toast(`配对令牌已生成，但刷新列表失败：${refreshErr?.message || "请手动刷新"}`, "error");
      });
    }
  }

  function bindEvents() {
    for (const btn of [...els.sideLinks, ...els.mobileTabs]) {
      btn.addEventListener("click", () => switchTab(btn.dataset.adminTab));
    }

    els.refreshBtn.addEventListener("click", loadActiveTab);
    els.dismissAdminAlertBtn.addEventListener("click", clearAdminError);
    els.dashGotoAccountsBtn.addEventListener("click", () => switchTab("accounts"));

    // Account modal
    els.addAccountBtn.addEventListener("click", () => openAccountModal(null));
    els.closeAccountModalBtn.addEventListener("click", closeAccountModal);
    els.cancelAccountModalBtn.addEventListener("click", closeAccountModal);
    for (const r of els.cookieModeRadios) {
      r.addEventListener("change", updateCookieModeUI);
    }
    els.accountForm.addEventListener("submit", submitAccountForm);

    // Browser extension pairing tokens
    els.pairingAccountSelect.addEventListener("change", syncPairingModeUI);
    els.pairingTokenForm.addEventListener("submit", handleCreatePairingTokenSubmit);

    els.copyPairingUrlBtn.addEventListener("click", async () => {
      const val = els.pairingServiceUrl.textContent;
      if (!val) return;
      try {
        await navigator.clipboard.writeText(val);
        toast("已复制服务地址", "ok");
      } catch {
        toast("剪贴板复制失败，请手动选中复制", "error");
      }
    });

    els.copyPairingTokenBtn.addEventListener("click", async () => {
      const val = els.oneTimePairingToken.textContent;
      if (!val) return;
      try {
        await navigator.clipboard.writeText(val);
        toast("已复制一次性配对令牌", "ok");
      } catch {
        toast("剪贴板复制失败，请手动选中复制", "error");
      }
    });

    els.dismissPairingTokenBtn.addEventListener("click", clearOneTimePairingToken);

    // Keys
    els.createKeyForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = els.newKeyName.value.trim();
      if (!name) {
        toast("请输入密钥名称", "error");
        return;
      }
      const scopes = [];
      if (els.scopeChat.checked) scopes.push("chat");
      if (els.scopeModels.checked) scopes.push("models");
      if (scopes.length === 0) {
        toast("请至少选择一个作用域", "error");
        return;
      }
      try {
        const res = await api.post("/api/admin/keys", { name, scopes });
        els.oneTimeKeyValue.textContent = res.key || "";
        els.oneTimeKeyBanner.classList.remove("is-hidden");
        els.newKeyName.value = "";
        await loadKeys();
        toast("API 密钥已生成，请立即复制保存", "ok");
      } catch (err) {
        toast(err.message || "创建密钥失败", "error");
      }
    });

    els.copyOneTimeKeyBtn.addEventListener("click", async () => {
      const val = els.oneTimeKeyValue.textContent;
      if (!val) return;
      try {
        await navigator.clipboard.writeText(val);
        toast("已复制 API 密钥", "ok");
      } catch {
        toast("剪贴板复制失败，请手动选中复制", "error");
      }
    });

    els.dismissOneTimeKeyBtn.addEventListener("click", clearOneTimeKey);

    // Logs pagination
    els.logsLimitSelect.addEventListener("change", () => {
      state.logsLimit = Number(els.logsLimitSelect.value) || 50;
      state.logsOffset = 0;
      loadLogs().catch((err) => showAdminError(err.message));
    });
    els.logsPrevBtn.addEventListener("click", () => {
      state.logsOffset = Math.max(0, state.logsOffset - state.logsLimit);
      loadLogs().catch((err) => showAdminError(err.message));
    });
    els.logsNextBtn.addEventListener("click", () => {
      if (state.lastLogsCount >= state.logsLimit) {
        state.logsOffset += state.logsLimit;
        loadLogs().catch((err) => showAdminError(err.message));
      }
    });

    // Settings
    els.settingsForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = {
        default_model: els.settingDefaultModel.value.trim(),
        account_timeout_s: Number(els.settingAccountTimeout.value),
        cooldown_base_s: Number(els.settingCooldownBase.value),
        cooldown_max_s: Number(els.settingCooldownMax.value),
        cooldown_auth_s: Number(els.settingCooldownAuth.value),
        cooldown_quota_s: Number(els.settingCooldownQuota.value),
        degrade_after: parseInt(els.settingDegradeAfter.value, 10),
        max_failover_attempts: parseInt(els.settingMaxFailover.value, 10),
        strict_affinity: Boolean(els.settingStrictAffinity.checked),
      };
      try {
        const res = await api.patch("/api/admin/settings", payload);
        populateSettingsForm(res.settings || {});
        toast("运行时设置已保存", "ok");
        if (typeof onPoolChanged === "function") {
          await onPoolChanged();
        }
      } catch (err) {
        toast(err.message || "保存配置失败", "error");
      }
    });

    // Password change
    els.changePasswordForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const cur = els.cpCurrent.value;
      const next = els.cpNew.value;
      const conf = els.cpConfirm.value;
      if (!cur || !next) {
        toast("请填写当前密码和新密码", "error");
        return;
      }
      if (next.length < 8) {
        toast("新密码长度不能少于 8 位", "error");
        return;
      }
      if (next !== conf) {
        toast("两次输入的新密码不一致", "error");
        return;
      }
      try {
        await api.post("/api/auth/password", {
          current_password: cur,
          new_password: next,
        });
        els.cpCurrent.value = "";
        els.cpNew.value = "";
        els.cpConfirm.value = "";
        toast("管理员密码已更新，其他会话已自动注销", "ok");
      } catch (err) {
        toast(err.message || "修改密码失败", "error");
      }
    });
  }

  bindEvents();

  return {
    supportsExtensionPairing: true,
    switchTab,
    loadActiveTab,
    setServiceInfo,
    reset() {
      state.creatingPairingToken = false;
      els.createPairingTokenBtn.disabled = false;
      clearOneTimeKey();
      clearOneTimePairingToken();
      clearAdminError();
      closeAccountModal();
      state.logsOffset = 0;
    },
  };
}
