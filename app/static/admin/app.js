/* 灵桥 GenieBridge 管理后台前端逻辑（原生 JS，无外部依赖） */
(() => {
  "use strict";

  const state = {
    providers: [],
    settings: null,
    routes: [],
    logs: [],
    stats: null,
    tab: "overview",
    logFilter: "",
    editingProviderId: null,
    toastTimer: null,
    logsTimer: null,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (value) =>
    String(value ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));

  const fmtInt = (n) => (typeof n === "number" && Number.isFinite(n) ? n.toLocaleString("zh-CN") : "—");

  const fmtTime = (iso) => {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    const pad = (x) => String(x).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  };

  // ------------------------------------------------------------------ API
  async function api(path, options = {}) {
    const method = options.method || "GET";
    const init = {
      method,
      credentials: "same-origin",
      headers: { "X-Requested-With": "fetch" },
    };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    let resp;
    try {
      resp = await fetch("/admin/api" + path, init);
    } catch (_) {
      throw new Error("无法连接管理服务，请检查网络或后端是否正常运行");
    }
    let data = null;
    try {
      data = await resp.json();
    } catch (_) {
      /* 非 JSON 响应 */
    }
    if (resp.status === 401 && path !== "/login") {
      showLogin();
      throw new Error("登录状态已失效，请重新登录");
    }
    if (!resp.ok) {
      const detail = data && typeof data.detail === "string" ? data.detail : `请求失败（HTTP ${resp.status}）`;
      throw new Error(detail);
    }
    return data;
  }

  // ------------------------------------------------------------------ 通用 UI
  function toast(message, type = "info") {
    const el = $("toast");
    el.textContent = message;
    el.className = `toast show ${type}`;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
  }

  function optionalNumber(id, label, { min, max, integer = false } = {}) {
    const raw = $(id).value.trim();
    if (raw === "") return null;
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error(`${label} 必须是数字`);
    if (integer && !Number.isInteger(value)) throw new Error(`${label} 必须是整数`);
    if (min !== undefined && value < min) throw new Error(`${label} 不能小于 ${min}`);
    if (max !== undefined && value > max) throw new Error(`${label} 不能大于 ${max}`);
    return value;
  }

  function showLogin() {
    stopLogsAuto();
    $("appView").classList.add("hidden");
    $("loginView").classList.remove("hidden");
    $("loginError").classList.add("hidden");
    $("loginUser").focus({ preventScroll: true });
  }

  function showApp() {
    $("loginView").classList.add("hidden");
    $("appView").classList.remove("hidden");
  }

  // ------------------------------------------------------------------ 数据加载
  async function loadProviders() {
    const data = await api("/providers");
    state.providers = data.items || [];
  }
  async function loadSettings() {
    state.settings = await api("/settings");
  }
  async function loadRoutes() {
    const data = await api("/routes");
    state.routes = data.items || [];
  }
  async function loadStats() {
    state.stats = await api("/stats");
  }
  async function loadLogs() {
    const query = new URLSearchParams({ limit: "150" });
    if (state.logFilter) query.set("status", state.logFilter);
    const data = await api("/logs?" + query.toString());
    state.logs = data.items || [];
    if (data.retention_days) $("logsRetention").textContent = data.retention_days;
    renderLogs();
  }

  async function loadAll() {
    const results = await Promise.allSettled([
      loadProviders(),
      loadSettings(),
      loadRoutes(),
      loadStats(),
      loadLogs(),
    ]);
    const failed = results.find(
      (r) => r.status === "rejected" && !String((r.reason && r.reason.message) || "").includes("登录")
    );
    if (failed) toast(failed.reason.message || "加载数据失败", "error");
    renderOverview();
    renderProviders();
    renderRouting();
    renderLogs();
  }

  async function refreshAfterMutation() {
    await Promise.all([loadProviders(), loadSettings(), loadRoutes(), loadStats()]);
    renderOverview();
    renderProviders();
    renderRouting();
  }

  // ------------------------------------------------------------------ 概览
  function renderOverview() {
    const s = state.settings;
    const st = state.stats;
    $("webhookUrl").textContent = `${location.origin}/skill/webhook`;

    if (st) {
      $("statProvidersEnabled").textContent = fmtInt(st.providers_enabled);
      $("statProvidersTotal").textContent = `/ ${fmtInt(st.providers_total)}`;
      $("statCalls").textContent = fmtInt(st.calls_24h);
      const parts = [`成功 ${st.success_24h}`, `降级 ${st.fallback_24h}`, `异常 ${st.error_24h}`];
      if (st.nodata_24h) parts.push(`未识别 ${st.nodata_24h}`);
      $("statCallsSub").textContent = parts.join(" · ");
      $("statSuccessRate").textContent =
        st.calls_24h && st.success_rate !== null ? `${(st.success_rate * 100).toFixed(1)}%` : "—";
      $("statSuccessSub").textContent = st.calls_24h ? `模型直答 ${st.success_24h} / ${st.calls_24h}` : "暂无调用数据";
      $("statLatency").textContent = st.avg_latency_ms !== null && st.avg_latency_ms !== undefined ? fmtInt(st.avg_latency_ms) : "—";
      $("statTokens").textContent = fmtInt(st.tokens_24h);
    }

    if (s) {
      $("policyTimeout").textContent = `${s.llm_timeout_ms} ms`;
      $("policyDeadline").textContent = `${s.hard_deadline_ms} ms`;
      $("policyFallback").textContent = `当前话术：“${s.fallback_reply}”`;
      $("policyContext").textContent = `${s.context_max_turns} 轮 · 回复上限 ${s.reply_max_chars} 字`;
      $("policyRetention").textContent = `保留最近 ${s.call_log_retention_days} 天`;
      $("pillLogRetention").textContent = `日志保留 ${s.call_log_retention_days} 天`;
      $("statLatencySub").textContent = `预算 ${s.llm_timeout_ms} ms · 硬截止 ${s.hard_deadline_ms} ms`;
    }
  }

  // ------------------------------------------------------------------ 模型 API
  function renderProviders() {
    const body = $("providersBody");
    const empty = $("providersEmpty");
    const defaultId = state.settings ? state.settings.default_provider_id : null;

    if (!state.providers.length) {
      body.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");
    body.innerHTML = state.providers
      .map((p) => {
        const isDefault = defaultId === p.id;
        const params =
          [
            p.temperature !== null ? `<span class="k">temp</span> ${esc(p.temperature)}` : "",
            p.top_p !== null ? `<span class="k">top_p</span> ${esc(p.top_p)}` : "",
            p.max_tokens !== null ? `<span class="k">max</span> ${esc(p.max_tokens)}` : "",
          ]
            .filter(Boolean)
            .join("<br>") || '<span class="muted-text">接口默认</span>';
        const timeout =
          p.timeout_ms !== null && p.timeout_ms !== undefined
            ? `${esc(p.timeout_ms)} ms`
            : '<span class="muted-text">默认</span>';
        return `<tr class="${p.enabled ? "" : "row-dim"}">
          <td>
            <div class="cell-title">
              <span class="p-name">${esc(p.name)}</span>
              ${isDefault ? '<span class="badge accent">默认</span>' : ""}
              ${p.enabled ? "" : '<span class="badge muted">停用</span>'}
            </div>
            ${p.notes ? `<div class="muted-text" style="margin-top:4px">${esc(p.notes)}</div>` : ""}
          </td>
          <td>
            <div class="p-url">${esc(p.base_url)}</div>
            <span class="p-model">${esc(p.model)}</span>
          </td>
          <td><span class="key-mask">${esc(p.api_key_masked)}</span></td>
          <td><div class="param-line">${params}</div></td>
          <td class="nowrap td-mono">${timeout}</td>
          <td>
            <label class="switch" title="${p.enabled ? "点击停用" : "点击启用"}">
              <input type="checkbox" data-action="toggle" data-id="${p.id}" ${p.enabled ? "checked" : ""} aria-label="启用状态">
              <span></span>
            </label>
          </td>
          <td class="col-actions">
            <div class="cell-actions">
              <button class="btn ghost small" type="button" data-action="test" data-id="${p.id}">测试</button>
              <button class="btn ghost small" type="button" data-action="edit" data-id="${p.id}">编辑</button>
              <button class="btn danger small" type="button" data-action="delete" data-id="${p.id}">删除</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // ------------------------------------------------------------------ 路由与提示词
  function providerOptions(selectedId, { includeEmpty = false, emptyLabel = "" } = {}) {
    const options = [];
    if (includeEmpty) options.push(`<option value="">${esc(emptyLabel)}</option>`);
    for (const p of state.providers) {
      const suffix = p.enabled ? "" : "（已停用）";
      options.push(
        `<option value="${p.id}" ${selectedId === p.id ? "selected" : ""}>${esc(p.name)} · ${esc(p.model)}${suffix}</option>`
      );
    }
    return options.join("");
  }

  function renderRouting() {
    const s = state.settings;
    const defSel = $("setDefaultProvider");
    defSel.innerHTML = providerOptions(s ? s.default_provider_id : null, {
      includeEmpty: true,
      emptyLabel: "未设置（统一返回降级话术）",
    });
    if (s) {
      defSel.value = s.default_provider_id == null ? "" : String(s.default_provider_id);
      $("setSystemPrompt").value = s.system_prompt || "";
      $("setMaxChars").value = s.reply_max_chars;
      $("setContextTurns").value = s.context_max_turns;
      $("setFallbackReply").value = s.fallback_reply || "";
    }

    const routeSel = $("routeProvider");
    const previous = routeSel.value;
    routeSel.innerHTML = state.providers.length
      ? providerOptions(null)
      : '<option value="">请先在“模型 API”中添加</option>';
    if (previous && state.providers.some((p) => String(p.id) === previous)) routeSel.value = previous;

    const body = $("routesBody");
    const empty = $("routesEmpty");
    if (!state.routes.length) {
      body.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");
    body.innerHTML = state.routes
      .map((r) => {
        const missing = !r.provider_id;
        return `<tr class="${r.enabled && !missing ? "" : "row-dim"}">
          <td><span class="link-id">${esc(r.skill_id)}</span></td>
          <td>${
            missing
              ? '<span class="badge warn">未指定模型</span>'
              : `${esc(r.provider_name)}${r.provider_enabled ? "" : ' <span class="badge muted">已停用</span>'}`
          }</td>
          <td>
            <label class="switch" title="${r.enabled ? "点击停用" : "点击启用"}">
              <input type="checkbox" data-action="toggle-route" data-id="${r.id}" ${r.enabled ? "checked" : ""} ${missing ? "disabled" : ""}>
              <span></span>
            </label>
          </td>
          <td class="col-actions">
            <div class="cell-actions">
              <button class="btn danger small" type="button" data-action="delete-route" data-id="${r.id}">删除</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  // ------------------------------------------------------------------ 日志
  function renderLogs() {
    const body = $("logsBody");
    const empty = $("logsEmpty");
    if (!state.logs.length) {
      body.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");
    const badges = {
      success: ["success", "成功"],
      fallback: ["warn", "降级"],
      error: ["danger", "异常"],
      nodata: ["muted", "未识别"],
    };
    body.innerHTML = state.logs
      .map((log) => {
        const [cls, label] = badges[log.status] || ["muted", log.status || "未知"];
        const intent = [log.skill_id, log.intent_name].filter(Boolean).map(esc).join(" / ") || "—";
        const reqId = log.request_id
          ? `<span class="td-mono" title="${esc(log.request_id)}">${esc(log.request_id.slice(0, 10))}${log.request_id.length > 10 ? "…" : ""}</span>`
          : "—";
        const query = log.query_preview ? `<span class="q">「${esc(log.query_preview)}」→ </span>` : "";
        let detail;
        if (log.status === "fallback" || log.status === "error") {
          detail = `${query}<span class="err">${esc(log.error_code || "ERROR")}</span>${
            log.error_message ? ` · ${esc(log.error_message)}` : ""
          }`;
        } else {
          detail = `${query}<span class="ans">${esc(log.reply_preview || "（未记录文本）")}</span>`;
        }
        const title = [
          log.query_preview ? `用户：${log.query_preview}` : "",
          log.reply_preview ? `回复：${log.reply_preview}` : "",
          log.error_message ? `错误：${log.error_message}` : "",
        ]
          .filter(Boolean)
          .join("\n");
        const tokens =
          log.total_tokens !== null && log.total_tokens !== undefined
            ? `<span title="prompt ${log.prompt_tokens ?? "-"} / completion ${log.completion_tokens ?? "-"}">${fmtInt(log.total_tokens)}</span>`
            : "—";
        return `<tr>
          <td class="td-time">${esc(fmtTime(log.ts))}</td>
          <td>${reqId}</td>
          <td>${intent}</td>
          <td>${log.model ? `<span class="p-model" style="margin-top:0">${esc(log.model)}</span>` : "—"}</td>
          <td><span class="badge ${cls}">${label}</span></td>
          <td class="td-mono nowrap">${fmtInt(log.latency_ms)} ms</td>
          <td class="td-mono nowrap">${tokens}</td>
          <td><div class="log-detail" title="${esc(title)}">${detail}</div></td>
        </tr>`;
      })
      .join("");
  }

  // ------------------------------------------------------------------ 模型弹窗
  const providerDialog = $("providerDialog");

  function openProviderDialog(provider) {
    state.editingProviderId = provider ? provider.id : null;
    $("providerDialogTitle").textContent = provider ? `编辑模型 API · ${provider.name}` : "新增模型 API";
    $("providerError").classList.add("hidden");
    $("pName").value = provider ? provider.name : "";
    $("pModel").value = provider ? provider.model : "";
    $("pBaseUrl").value = provider ? provider.base_url : "";
    $("pApiKey").value = "";
    $("pApiKey").placeholder = provider
      ? `留空表示不修改（当前：${provider.api_key_masked}）`
      : "粘贴 API Key（仅提交一次，加密存储）";
    $("pApiKeyReq").classList.toggle("hidden", Boolean(provider));
    $("pApiKeyHint").textContent = provider
      ? "留空则保留现有密钥；填写新值将覆盖并重新加密。"
      : "使用 AES-256-GCM 加密后落库；接口与页面仅显示末 4 位。";
    $("pTemperature").value = provider && provider.temperature !== null ? provider.temperature : "";
    $("pTopP").value = provider && provider.top_p !== null ? provider.top_p : "";
    $("pMaxTokens").value = provider && provider.max_tokens !== null ? provider.max_tokens : "";
    $("pTimeout").value = provider && provider.timeout_ms !== null ? provider.timeout_ms : "";
    $("pNotes").value = provider ? provider.notes || "" : "";
    $("pEnabled").checked = provider ? Boolean(provider.enabled) : true;
    providerDialog.showModal();
    $("pName").focus({ preventScroll: true });
  }

  async function submitProviderForm(event) {
    event.preventDefault();
    const errEl = $("providerError");
    const showError = (msg) => {
      errEl.textContent = msg;
      errEl.classList.remove("hidden");
    };
    errEl.classList.add("hidden");
    try {
      const name = $("pName").value.trim();
      const model = $("pModel").value.trim();
      const baseUrl = $("pBaseUrl").value.trim();
      const apiKey = $("pApiKey").value.trim();
      if (!name || !model || !baseUrl) throw new Error("请填写名称、模型名称与接口地址");
      if (!state.editingProviderId && !apiKey) throw new Error("请填写 API 密钥");
      if (!/^https?:\/\//i.test(baseUrl)) throw new Error("接口地址需以 http:// 或 https:// 开头");

      const payload = {
        name,
        model,
        base_url: baseUrl,
        temperature: optionalNumber("pTemperature", "temperature", { min: 0, max: 2 }),
        top_p: optionalNumber("pTopP", "top_p", { min: 0, max: 1 }),
        max_tokens: optionalNumber("pMaxTokens", "max_tokens", { min: 1, max: 8192, integer: true }),
        timeout_ms: optionalNumber("pTimeout", "请求超时", { min: 200, max: 1800, integer: true }),
        enabled: $("pEnabled").checked,
        notes: $("pNotes").value.trim() || null,
      };
      if (apiKey) payload.api_key = apiKey;

      const saveBtn = $("providerSaveBtn");
      const editing = Boolean(state.editingProviderId);
      saveBtn.disabled = true;
      saveBtn.textContent = "保存中…";
      try {
        if (editing) await api(`/providers/${state.editingProviderId}`, { method: "PUT", body: payload });
        else await api("/providers", { method: "POST", body: payload });
        providerDialog.close();
        toast(editing ? "模型 API 已更新" : "模型 API 已添加", "success");
        await refreshAfterMutation();
      } finally {
        saveBtn.disabled = false;
        saveBtn.textContent = "保存模型 API";
      }
    } catch (err) {
      showError(err.message);
    }
  }

  // ------------------------------------------------------------------ 标签切换与日志轮询
  function stopLogsAuto() {
    if (state.logsTimer) {
      clearInterval(state.logsTimer);
      state.logsTimer = null;
    }
  }

  function startLogsAuto() {
    stopLogsAuto();
    state.logsTimer = setInterval(() => {
      if (state.tab === "logs") loadLogs().catch(() => {});
    }, 10000);
  }

  function switchTab(tab) {
    state.tab = tab;
    document.querySelectorAll("#tabs .tab").forEach((btn) => btn.classList.toggle("active", btn.dataset.tab === tab));
    document.querySelectorAll(".panel").forEach((panel) => panel.classList.toggle("active", panel.id === `panel-${tab}`));

    if (tab === "logs") {
      loadLogs().catch((err) => toast(err.message, "error"));
      startLogsAuto();
    } else {
      stopLogsAuto();
    }
    if (tab === "overview") {
      Promise.all([loadStats(), loadSettings()]).then(renderOverview).catch(() => {});
    } else if (tab === "providers") {
      Promise.all([loadProviders(), loadSettings()]).then(renderProviders).catch(() => {});
    } else if (tab === "routing") {
      Promise.all([loadSettings(), loadProviders(), loadRoutes()]).then(renderRouting).catch(() => {});
    }
  }

  // ------------------------------------------------------------------ 事件绑定
  function wireEvents() {
    $("loginForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const errEl = $("loginError");
      errEl.classList.add("hidden");
      const username = $("loginUser").value.trim();
      const password = $("loginPass").value;
      if (!username || !password) {
        errEl.textContent = "请输入账号与密码";
        errEl.classList.remove("hidden");
        return;
      }
      const btn = $("loginBtn");
      btn.disabled = true;
      btn.textContent = "验证中…";
      try {
        const me = await api("/login", { method: "POST", body: { username, password } });
        $("loginPass").value = "";
        await enterApp(me);
      } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      } finally {
        btn.disabled = false;
        btn.textContent = "进入控制台";
      }
    });

    $("logoutBtn").addEventListener("click", async () => {
      try {
        await api("/logout", { method: "POST", body: {} });
      } catch (_) {
        /* 忽略登出接口异常，直接回登录页 */
      }
      state.providers = [];
      state.routes = [];
      state.logs = [];
      state.settings = null;
      state.stats = null;
      showLogin();
    });

    $("tabs").addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-tab]");
      if (btn) switchTab(btn.dataset.tab);
    });

    $("copyWebhookBtn").addEventListener("click", async () => {
      const text = `${location.origin}/skill/webhook`;
      try {
        await navigator.clipboard.writeText(text);
        toast("Webhook 地址已复制", "success");
      } catch (_) {
        const area = document.createElement("textarea");
        area.value = text;
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        try {
          document.execCommand("copy");
          toast("Webhook 地址已复制", "success");
        } catch (e) {
          toast(`复制失败，请手动复制：${text}`, "error");
        }
        area.remove();
      }
    });

    // 模型 API 列表操作
    $("addProviderBtn").addEventListener("click", () => openProviderDialog(null));
    $("providerForm").addEventListener("submit", submitProviderForm);
    $("providerDialogClose").addEventListener("click", () => providerDialog.close());
    $("providerCancelBtn").addEventListener("click", () => providerDialog.close());
    providerDialog.addEventListener("click", (event) => {
      if (event.target === providerDialog) providerDialog.close();
    });

    $("providersBody").addEventListener("click", async (event) => {
      const btn = event.target.closest("button[data-action]");
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const provider = state.providers.find((p) => p.id === id);
      if (!provider) return;

      if (btn.dataset.action === "edit") {
        openProviderDialog(provider);
        return;
      }
      if (btn.dataset.action === "delete") {
        if (!confirm(`确定删除模型 API「${provider.name}」？引用它的技能路由会被停用。`)) return;
        btn.disabled = true;
        try {
          await api(`/providers/${id}`, { method: "DELETE" });
          toast("模型 API 已删除", "success");
          await refreshAfterMutation();
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false;
        }
        return;
      }
      if (btn.dataset.action === "test") {
        const original = btn.textContent;
        btn.disabled = true;
        btn.textContent = "测试中…";
        try {
          const result = await api(`/providers/${id}/test`, { method: "POST", body: {} });
          if (result.ok) {
            toast(`连通成功 · ${result.latency_ms} ms · 模型回复：${result.reply || "（空）"}`, "success");
          } else {
            toast(`连通失败（${result.error_code || "ERROR"}）：${result.error_message || "未知错误"}`, "error");
          }
        } catch (err) {
          toast(err.message, "error");
        } finally {
          btn.disabled = false;
          btn.textContent = original;
        }
      }
    });

    $("providersBody").addEventListener("change", async (event) => {
      const input = event.target.closest('input[data-action="toggle"]');
      if (!input) return;
      const id = Number(input.dataset.id);
      const enabled = input.checked;
      input.disabled = true;
      try {
        await api(`/providers/${id}`, { method: "PUT", body: { enabled } });
        toast(enabled ? "模型 API 已启用" : "模型 API 已停用", "success");
        await refreshAfterMutation();
      } catch (err) {
        input.checked = !enabled;
        toast(err.message, "error");
      } finally {
        input.disabled = false;
      }
    });

    // 全局设置保存
    $("settingsForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const btn = $("saveSettingsBtn");
      try {
        const providerRaw = $("setDefaultProvider").value;
        const payload = {
          default_provider_id: providerRaw === "" ? null : Number(providerRaw),
          system_prompt: $("setSystemPrompt").value.trim(),
          reply_max_chars: optionalNumber("setMaxChars", "回复字数上限", { min: 20, max: 100, integer: true }),
          context_max_turns: optionalNumber("setContextTurns", "多轮上下文轮数", { min: 1, max: 10, integer: true }),
          fallback_reply: $("setFallbackReply").value.trim(),
        };
        if (!payload.system_prompt) throw new Error("系统提示词不能为空");
        if (!payload.fallback_reply) throw new Error("降级话术不能为空");
        if (payload.reply_max_chars === null) throw new Error("请填写回复字数上限");
        if (payload.context_max_turns === null) throw new Error("请填写多轮上下文轮数");
        btn.disabled = true;
        btn.textContent = "保存中…";
        try {
          state.settings = await api("/settings", { method: "PUT", body: payload });
          toast("全局设置已保存", "success");
          await refreshAfterMutation();
        } finally {
          btn.disabled = false;
          btn.textContent = "保存设置";
        }
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // 技能路由
    $("routeForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const skillId = $("routeSkillId").value.trim();
      const providerId = Number($("routeProvider").value);
      if (!skillId) return toast("请填写技能 ID", "error");
      if (!providerId) return toast("请先配置并选择一个模型 API", "error");
      const btn = event.target.querySelector('button[type="submit"]');
      btn.disabled = true;
      try {
        await api("/routes", { method: "POST", body: { skill_id: skillId, provider_id: providerId, enabled: true } });
        $("routeSkillId").value = "";
        toast("技能路由已添加", "success");
        await Promise.all([loadRoutes(), loadStats()]);
        renderRouting();
        renderOverview();
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    $("routesBody").addEventListener("click", async (event) => {
      const btn = event.target.closest('button[data-action="delete-route"]');
      if (!btn) return;
      const id = Number(btn.dataset.id);
      const route = state.routes.find((r) => r.id === id);
      if (!route) return;
      if (!confirm(`删除技能路由「${route.skill_id}」？该技能将回退使用默认模型。`)) return;
      btn.disabled = true;
      try {
        await api(`/routes/${id}`, { method: "DELETE" });
        toast("技能路由已删除", "success");
        await Promise.all([loadRoutes(), loadStats()]);
        renderRouting();
        renderOverview();
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });

    $("routesBody").addEventListener("change", async (event) => {
      const input = event.target.closest('input[data-action="toggle-route"]');
      if (!input) return;
      const id = Number(input.dataset.id);
      const enabled = input.checked;
      input.disabled = true;
      try {
        await api(`/routes/${id}`, { method: "PUT", body: { enabled } });
        await Promise.all([loadRoutes(), loadStats()]);
        toast(enabled ? "技能路由已启用" : "技能路由已停用", "success");
        renderRouting();
        renderOverview();
      } catch (err) {
        input.checked = !enabled;
        input.disabled = false;
        toast(err.message, "error");
      }
    });

    // 日志筛选与刷新
    $("logFilters").addEventListener("click", (event) => {
      const chip = event.target.closest("button[data-status]");
      if (!chip) return;
      state.logFilter = chip.dataset.status || "";
      document.querySelectorAll("#logFilters .chip").forEach((c) => c.classList.toggle("active", c === chip));
      loadLogs().catch((err) => toast(err.message, "error"));
    });

    $("refreshLogsBtn").addEventListener("click", async () => {
      const btn = $("refreshLogsBtn");
      btn.disabled = true;
      try {
        await loadLogs();
        await loadStats().then(renderOverview);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });
  }

  async function enterApp(me) {
    $("userName").textContent = me.username || "";
    $("envChip").textContent = me.env || "production";
    showApp();
    switchTab("overview");
    await loadAll();
  }

  async function boot() {
    wireEvents();
    try {
      const me = await api("/me");
      await enterApp(me);
    } catch (_) {
      showLogin();
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
