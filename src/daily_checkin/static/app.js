"use strict";

(() => {
  const get = (id) => document.getElementById(id);
  const ui = {
    list: get("site-list"), search: get("search"), filter: get("status-filter"),
    refresh: get("refresh"), checkAll: get("check-all"), executeAll: get("execute-all"),
    notice: get("notice"), job: get("job-status"), connection: get("connection-status"),
    count: get("site-count"), done: get("done-count"), attention: get("attention-count"),
    ready: get("ready-count"), uncertain: get("uncertain-count"), disabledCount: get("disabled-count"),
    visible: get("visible-count"), updated: get("last-updated"), solver: get("solver-status"),
    empty: get("empty-state"), emptyTitle: get("empty-title"), emptyText: get("empty-description"),
    dialog: get("action-dialog"), dialogTitle: get("dialog-title"),
    dialogDescription: get("dialog-description"), targets: get("dialog-targets"),
    safety: get("dialog-safety"), confirm: get("confirm-action"), cancel: get("cancel-action"),
    viewDashboard: get("view-dashboard"), viewManage: get("view-manage"),
    dashboardView: get("dashboard-view"), manageView: get("manage-view"),
    manageList: get("manage-list"), manageSearch: get("manage-search"),
    manageRefresh: get("manage-refresh"), manageVisible: get("manage-visible-count"),
    manageEmpty: get("manage-empty-state"),
  };
  const state = {
    csrfToken: null, sites: [], solver: {}, job: {running: false},
    ready: false, loading: false, sending: false, confirmation: null,
    timer: null, pollCount: 0, pollPaused: false, lastInteraction: Date.now(),
    collapsed: new Set(), view: "dashboard",
  };
  const POLL_DELAY = 2500;
  const MAX_JOB_POLLS = 120;
  const IDLE_AFTER = 60000;
  const STATUS = {
    ready: ["待签到", "neutral"], due: ["待签到", "neutral"],
    success: ["已签到", "success"], already: ["已确认签到", "success"],
    needs_login: ["待登录", "attention"], needs_verification: ["待人工验证", "attention"],
    identity_mismatch: ["账户不匹配", "attention"], rate_limited: ["暂受限制", "attention"],
    unsupported: ["暂不支持", "attention"], failed: ["请求未完成", "error"],
    skipped: ["已跳过", "neutral"], pending: ["结果确认中", "uncertain"],
    uncertain: ["待核对", "uncertain"], unknown: ["结果未知 · 待核对", "uncertain"],
  };
  const NEEDS_HUMAN = new Set(["needs_login", "needs_verification", "identity_mismatch", "unsupported"]);

  // Group order matters: the most actionable groups come first.
  const GROUPS = [
    {key: "attention", title: "待人工处理", hint: "需要登录、验证或核对账户"},
    {key: "uncertain", title: "待核对", hint: "结果未知，先查询回执"},
    {key: "ready", title: "可发起签到", hint: "已绑定且今日未确认"},
    {key: "confirmed", title: "今日已确认", hint: "按各站配置时区"},
    {key: "other", title: "其他站点", hint: "未查询或已跳过"},
    {key: "disabled", title: "已停用", hint: "不参与批量签到与计划任务"},
  ];

  class DisplayError extends Error {}

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  function showNotice(message, kind = "error") {
    ui.notice.textContent = message;
    ui.notice.dataset.kind = kind;
    ui.notice.hidden = false;
  }

  async function api(path, {method = "GET", body} = {}) {
    const headers = {Accept: "application/json"};
    if (method !== "GET") {
      if (!state.csrfToken) throw new DisplayError("本机会话尚未就绪，请先刷新列表。");
      headers["Content-Type"] = "application/json";
      headers["X-Checkin-Token"] = state.csrfToken;
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(path, {
        method, headers, credentials: "same-origin", cache: "no-store",
        signal: controller.signal, ...(body === undefined ? {} : {body: JSON.stringify(body)}),
      });
      let result;
      try {
        result = await response.json();
      } catch {
        throw new DisplayError("本机服务返回了无法读取的结果，请刷新查询。");
      }
      if (!response.ok) {
        throw new DisplayError(typeof result?.detail === "string"
          ? result.detail : `请求未完成（HTTP ${response.status}），请刷新查询。`);
      }
      return result;
    } catch (error) {
      if (error instanceof DisplayError) throw error;
      throw new DisplayError("无法连接本机服务或请求超时。已发出的操作可能仍在进行，请刷新查询，不要重复签到。");
    } finally {
      clearTimeout(timeout);
    }
  }

  function stopPolling() {
    if (state.timer !== null) clearTimeout(state.timer);
    state.timer = null;
  }

  function siteDay(site) {
    try {
      const parts = new Intl.DateTimeFormat("en-US", {
        timeZone: site.timezone, year: "numeric", month: "2-digit", day: "2-digit",
      }).formatToParts(new Date());
      const part = (type) => parts.find((entry) => entry.type === type).value;
      return `${part("year")}-${part("month")}-${part("day")}`;
    } catch {
      return null;
    }
  }

  function isUnresolved(site) {
    if (!site.last_result) return false;
    const raw = site.last_result?.state;
    return ["pending", "uncertain", "unknown"].includes(raw) || !Object.hasOwn(STATUS, raw);
  }

  function isConfirmed(site) {
    const result = site.last_result;
    return Boolean(result && ["success", "already"].includes(result.state)
      && result.day && result.day === siteDay(site));
  }

  function currentRunResult(site) {
    if (state.job.kind !== "run" || !Array.isArray(state.job.results)) return null;
    const day = siteDay(site);
    // Read the current snapshot, not a sticky cache: new jobs and site days expire it.
    return day ? state.job.results.find((result) => result?.site_id === site.id && result.day === day) || null : null;
  }

  function canExecute(site) {
    const recent = currentRunResult(site);
    return site.enabled && site.bound && !isUnresolved(site) && !isConfirmed(site)
      && !NEEDS_HUMAN.has(site.last_result?.state) && site.last_result?.state !== "rate_limited"
      && (!recent || ["due", "ready", "failed"].includes(recent.state));
  }

  function statusFor(site) {
    if (isUnresolved(site)) return Object.hasOwn(STATUS, site.last_result.state)
      ? STATUS[site.last_result.state] : ["结果未知 · 待核对", "uncertain"];
    if (!site.bound) return STATUS.needs_login;
    const raw = site.last_result?.state;
    if (!raw) return ["未查询", "neutral"];
    if (["success", "already"].includes(raw) && !isConfirmed(site)) return ["上次已确认", "neutral"];
    return STATUS[raw] || ["结果未知 · 待核对", "uncertain"];
  }

  function matches(site) {
    const query = ui.search.value.trim().toLocaleLowerCase();
    if (query && !`${site.name} ${site.origin}`.toLocaleLowerCase().includes(query)) return false;
    switch (ui.filter.value) {
      case "confirmed": return isConfirmed(site);
      case "ready": return canExecute(site);
      case "needs_login": return !site.bound || site.last_result?.state === "needs_login";
      case "attention": return !site.bound || NEEDS_HUMAN.has(site.last_result?.state);
      case "uncertain": return isUnresolved(site);
      case "disabled": return !site.enabled;
      default: return true;
    }
  }

  function groupOf(site) {
    if (!site.enabled) return "disabled";
    if (isUnresolved(site)) return "uncertain";
    if (isConfirmed(site)) return "confirmed";
    if (!site.bound || NEEDS_HUMAN.has(site.last_result?.state)) return "attention";
    if (canExecute(site)) return "ready";
    return "other";
  }

  function groupMatches(site, key) {
    switch (key) {
      case "attention": return !site.bound || NEEDS_HUMAN.has(site.last_result?.state);
      case "uncertain": return isUnresolved(site);
      case "ready": return canExecute(site);
      case "confirmed": return isConfirmed(site);
      case "disabled": return !site.enabled;
      default: return true;
    }
  }

  function busy() {
    return state.sending || state.loading || state.job.running;
  }

  function button(site, action, text, className, handler, disabled = false) {
    const control = node("button", `button ${className}`, text);
    control.type = "button";
    control.id = site ? `${site.id}-${action}` : `${action}-group`;
    control.dataset.action = action;
    control.disabled = !state.ready || busy() || disabled;
    control.setAttribute("aria-label", site ? `${site.name}：${text}` : text);
    control.addEventListener("click", handler);
    return control;
  }

  function preference(site, key, labelText, choices) {
    const field = node("div", "preference-field");
    const label = node("label", "preference-label", labelText);
    const select = node("select");
    select.id = `${site.id}-${key}`;
    label.htmlFor = select.id;
    select.dataset.action = key;
    select.setAttribute("aria-label", `${site.name}：${labelText}`);
    for (const [value, text] of choices) {
      const option = node("option", "", text);
      option.value = value;
      select.append(option);
    }
    select.value = site[key];
    select.disabled = !state.ready || busy();
    select.addEventListener("change", () => patchSite(site, {[key]: select.value}));
    field.append(label, select);
    return field;
  }

  function renderSite(site, index) {
    const row = node("article", "site-row");
    row.dataset.siteId = site.id;
    const identity = node("div", "site-identity");
    const heading = node("div", "site-heading");
    const number = node("span", "site-number", String(index + 1).padStart(2, "0"));
    number.setAttribute("aria-hidden", "true");
    const details = node("div");
    const title = node("h3", "site-name", site.name);
    title.id = `${site.id}-name`;
    row.setAttribute("aria-labelledby", title.id);
    details.append(title, node("span", "site-origin", site.origin));
    details.append(node("p", "site-provenance", `${site.source === "builtin" ? "内置适配" : "导入站点"} · 未真实验收`));
    const zone = node("p", "site-timezone", `${site.timezone_verified ? "配置时区" : "时区未确认"} · ${site.timezone || "未配置"}`);
    zone.dataset.verified = String(Boolean(site.timezone_verified));
    details.append(zone);
    heading.append(number, details);
    identity.append(heading);

    const result = node("div", "site-result");
    const receipt = node("div");
    receipt.dataset.resultSource = "receipt";
    if (site.last_result) receipt.append(node("p", "result-day", "本地回执"));
    const line = node("div", "status-line");
    const [label, tone] = statusFor(site);
    const status = node("span", "state-tag", label);
    status.dataset.tone = tone;
    line.append(status);
    if (!site.enabled) line.append(node("span", "disabled-tag", "已停用"));
    receipt.append(line);
    const message = isUnresolved(site)
      ? "先查询回执核对，不会再次提交。"
      : (!site.bound ? "请在专用浏览器登录，核验并绑定本站账户。" : "");
    if (message) receipt.append(node("p", "result-message", message));
    if (site.last_result?.message) receipt.append(node("p", "result-message", site.last_result.message));
    if (site.last_result?.day) receipt.append(node("p", "result-day", `记录日期：${site.last_result.day}`));
    const reward = site.last_result?.reward;
    if (typeof reward === "number" && Number.isFinite(reward)) {
      receipt.append(node("p", "result-reward", `记录奖励：${reward} ${site.last_result.reward_unit || "quota"}（原始单位）`));
    }
    result.append(receipt);
    const recent = currentRunResult(site);
    if (recent) {
      const transient = node("div");
      transient.dataset.resultSource = "job";
      transient.setAttribute("aria-label", "最近任务结果");
      transient.append(node("p", "result-day", "最近任务结果 · 临时，不替代本地回执"));
      const [runLabel, runTone] = Object.hasOwn(STATUS, recent.state) ? STATUS[recent.state] : STATUS.unknown;
      const runStatus = node("span", "state-tag", runLabel);
      runStatus.dataset.tone = runTone;
      transient.append(runStatus);
      if (recent.message) transient.append(node("p", "result-message", recent.message));
      if (recent.state === "skipped") {
        transient.append(node("p", "result-message", "本次已跳过，暂不提供再次签到。可先查状态核对；限制是否解除由后台判断。"));
      }
      result.append(transient);
    }

    const controls = node("div", "site-controls");
    const preferences = node("div", "site-preferences");
    const enabledLabel = node("label", "enabled-field");
    const enabled = node("input");
    enabled.type = "checkbox";
    enabled.id = `${site.id}-enabled`;
    enabled.dataset.action = "enabled";
    enabled.checked = Boolean(site.enabled);
    enabled.disabled = !state.ready || busy();
    enabled.setAttribute("aria-label", `${site.name}：启用，参与批量及已安装的计划任务`);
    enabled.addEventListener("change", () => patchSite(site, {enabled: enabled.checked}));
    enabledLabel.append(enabled, node("span", "", "启用"));
    preferences.append(enabledLabel,
      preference(site, "login_method", "登录方式", [["manual", "手动登录"], ["linuxdo", "LinuxDO"], ["github", "GitHub"], ["rainyun-auto", "雨云密码登录"]]),
      preference(site, "login_surface", "登录浏览器", [["dedicated", "专用浏览器"], ["daily", "日常浏览器 · 助手"]]),
      preference(site, "solver", "验证服务", [["none", "不使用"], ["solverq", "SolverQ"], ["pigeon", "Pigeon"]]));
    const actions = node("div", "site-actions");
    actions.append(
      button(site, "login", "登录 / 处理", "button-text", () => askLogin(site)),
      button(site, "status", "查状态", "button-quiet", () => runSites([site.id], false), !site.enabled),
      button(site, "execute", isUnresolved(site) ? "待核对" : "签到", "button-primary", () => askExecute([site.id]), !canExecute(site)));
    controls.append(preferences, actions);
    row.append(identity, result, controls);
    return row;
  }

  function renderGroup(group, sites) {
    if (!sites.length) return null;
    const collapsed = state.collapsed.has(group.key);
    const section = node("section", "site-group");
    section.dataset.group = group.key;
    const header = node("div", "group-header");
    const toggle = node("button", "group-toggle");
    toggle.type = "button";
    toggle.dataset.action = "collapse";
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.append(node("span", "group-caret", collapsed ? "▸" : "▾"),
      node("span", "group-title", group.title),
      node("span", "group-count", String(sites.length)),
      node("span", "group-hint", group.hint));
    toggle.addEventListener("click", () => {
      if (collapsed) state.collapsed.delete(group.key);
      else state.collapsed.add(group.key);
      render();
    });
    header.append(toggle);
    if (group.key !== "disabled") {
      const batchEnable = button(null, "batch-enable", "全部启用", "button-text", () => setGroupEnabled(sites, true));
      const batchDisable = button(null, "batch-disable", "全部停用", "button-text", () => setGroupEnabled(sites, false));
      batchEnable.setAttribute("aria-label", `${group.title}：全部启用`);
      batchDisable.setAttribute("aria-label", `${group.title}：全部停用`);
      header.append(batchEnable, batchDisable);
    } else {
      header.append(button(null, "batch-enable", "全部启用", "button-text", () => setGroupEnabled(sites, true)));
    }
    section.append(header);
    if (!collapsed) section.append(...sites.map((site) => renderSite(site, state.sites.indexOf(site))));
    return section;
  }

  function renderManageRow(site) {
    const row = node("article", "manage-row");
    row.dataset.siteId = site.id;
    const identity = node("div", "manage-identity");
    const title = node("h3", "site-name", site.name);
    title.id = `${site.id}-manage-name`;
    row.setAttribute("aria-labelledby", title.id);
    identity.append(title, node("span", "site-origin", site.origin),
      node("span", "manage-source", site.source === "builtin" ? "内置适配" : "导入站点"));
    const meta = node("div", "manage-meta");
    meta.append(node("span", `state-tag`, site.bound ? "已绑定" : "未绑定"));
    meta.children[0].dataset.tone = site.bound ? "success" : "attention";
    if (!site.enabled) meta.append(node("span", "disabled-tag", "已停用"));
    const controls = node("div", "manage-controls");
    const enabledLabel = node("label", "enabled-field");
    const enabled = node("input");
    enabled.type = "checkbox";
    enabled.id = `${site.id}-manage-enabled`;
    enabled.dataset.action = "enabled";
    enabled.checked = Boolean(site.enabled);
    enabled.disabled = !state.ready || busy();
    enabled.setAttribute("aria-label", `${site.name}：启用，参与批量及已安装的计划任务`);
    enabled.addEventListener("change", () => patchSite(site, {enabled: enabled.checked}));
    enabledLabel.append(enabled, node("span", "", "启用"));
    const remove = button(site, "delete", "删除", "button-danger", () => askDelete(site));
    controls.append(enabledLabel, remove);
    row.append(identity, meta, controls);
    return row;
  }

  function renderManage() {
    const query = ui.manageSearch.value.trim().toLocaleLowerCase();
    const visible = state.sites.filter((site) =>
      !query || `${site.name} ${site.origin}`.toLocaleLowerCase().includes(query));
    ui.manageList.replaceChildren(...visible.map(renderManageRow));
    ui.manageList.setAttribute("aria-busy", String(state.loading));
    ui.manageVisible.textContent = state.sites.length
      ? `显示 ${visible.length} / ${state.sites.length} 个站点` : "本地站点清单";
    ui.manageEmpty.hidden = visible.length > 0 || state.loading || !state.ready;
  }

  function render() {
    const focused = document.activeElement?.id;
    const manageFocused = state.view === "manage";
    ui.viewDashboard.setAttribute("aria-selected", String(state.view === "dashboard"));
    ui.viewManage.setAttribute("aria-selected", String(state.view === "manage"));
    ui.dashboardView.hidden = state.view !== "dashboard";
    ui.manageView.hidden = state.view !== "manage";
    const visible = state.sites.filter(matches);
    const grouped = new Map(GROUPS.map((group) => [group.key, []]));
    for (const site of visible) grouped.get(groupOf(site)).push(site);
    ui.list.replaceChildren(...GROUPS
      .map((group) => renderGroup(group, grouped.get(group.key)))
      .filter(Boolean));
    ui.list.setAttribute("aria-busy", String(state.loading));
    ui.count.textContent = state.ready || state.sites.length ? state.sites.length : "—";
    ui.done.textContent = state.ready || state.sites.length ? state.sites.filter(isConfirmed).length : "—";
    ui.attention.textContent = state.ready || state.sites.length
      ? state.sites.filter((site) => !site.bound || isUnresolved(site) || NEEDS_HUMAN.has(site.last_result?.state)).length : "—";
    ui.ready.textContent = state.ready || state.sites.length ? state.sites.filter(canExecute).length : "—";
    ui.uncertain.textContent = state.ready || state.sites.length ? state.sites.filter(isUnresolved).length : "—";
    ui.disabledCount.textContent = state.ready || state.sites.length ? state.sites.filter((site) => !site.enabled).length : "—";
    ui.visible.textContent = state.sites.length ? `显示 ${visible.length} / ${state.sites.length} 个站点` : "本地站点清单";
    ui.empty.hidden = visible.length > 0 || state.loading || !state.ready;
    ui.emptyTitle.textContent = state.sites.length ? "没有匹配的站点" : "从本地清单开始";
    ui.emptyText.textContent = state.sites.length ? "换一个关键词或状态筛选试试。" : "请先运行 python -m daily_checkin init，或用 import-backup 导入元数据。";
    ui.refresh.disabled = state.loading || state.sending;
    ui.checkAll.disabled = !state.ready || busy() || !state.sites.some((site) => site.enabled);
    ui.executeAll.disabled = !state.ready || busy() || !state.sites.some(canExecute);
    ui.connection.textContent = state.ready ? "本机已连接" : (state.loading ? "正在连接" : "连接未就绪");
    ui.job.dataset.running = String(Boolean(state.job.running));
    ui.job.textContent = state.job.running
      ? (state.pollPaused ? "后台任务可能仍在进行；自动刷新已暂停，请点「刷新列表」。"
        : state.job.kind === "login" ? "等待专用浏览器登录与人工处理，请勿重复操作。" : "后台正在处理站点，请勿重复提交。")
      : (state.ready ? "当前没有界面任务。查询或签到，由你发起。" : "无法确认后台状态，请检查本机服务并刷新。");
    renderManage();
    if (focused) get(focused)?.focus({preventScroll: true});
    if (manageFocused && state.view === "manage") return;
  }

  function renderSolver() {
    const configured = (name) => state.solver[`${name}_configured`] ? "已配置" : "未配置";
    ui.solver.textContent = `SolverQ：${configured("solverq")}；Pigeon：${configured("pigeon")}。默认不使用，密钥仅从环境变量读取。`;
  }

  function schedulePoll() {
    stopPolling();
    if (!state.ready || !state.job.running || document.hidden) return;
    if (state.pollCount >= MAX_JOB_POLLS || Date.now() - state.lastInteraction >= IDLE_AFTER) {
      state.pollPaused = true;
      render();
      return;
    }
    state.timer = setTimeout(async () => {
      state.timer = null;
      state.pollCount += 1;
      try {
        state.job = await api("/api/job");
        const data = await api("/api/sites");
        state.sites = data.sites;
        ui.updated.textContent = `本机更新 ${new Date().toLocaleTimeString("zh-CN", {hour12: false})}`;
        if (state.job.error) showNotice(state.job.error);
        render();
        schedulePoll();
      } catch (error) {
        state.ready = false;
        state.pollPaused = true;
        stopPolling();
        showNotice(error.message);
        render();
      }
    }, POLL_DELAY);
  }

  async function refresh({session = true, restartPolling = true} = {}) {
    if (state.loading) return;
    stopPolling();
    state.loading = true;
    if (restartPolling) {
      state.pollCount = 0;
      state.pollPaused = false;
      state.lastInteraction = Date.now();
    }
    render();
    try {
      if (session) {
        const data = await api("/api/session");
        if (typeof data.csrf_token !== "string" || !data.csrf_token) throw new DisplayError("本机服务未提供有效会话，请重新启动后刷新。");
        state.csrfToken = data.csrf_token;
        state.solver = data.solver || {};
        renderSolver();
      }
      const [data, job] = await Promise.all([api("/api/sites"), api("/api/job")]);
      if (!Array.isArray(data.sites) || typeof job.running !== "boolean") throw new DisplayError("本机记录格式不正确，请检查服务版本。");
      state.sites = data.sites;
      state.job = job;
      state.ready = Boolean(state.csrfToken);
      ui.updated.textContent = `本机更新 ${new Date().toLocaleTimeString("zh-CN", {hour12: false})}`;
      if (job.error) showNotice(job.error);
    } catch (error) {
      state.ready = false;
      state.pollPaused = true;
      showNotice(error.message);
    } finally {
      state.loading = false;
      render();
      schedulePoll();
    }
  }

  async function perform(path, body, method, message) {
    if (!state.ready || busy()) return;
    const restoreFocus = document.activeElement?.id;
    state.sending = true;
    stopPolling();
    ui.notice.hidden = true;
    render();
    try {
      await api(path, {method, body});
      if (message) showNotice(message, "info");
      await refresh({session: false});
    } catch (error) {
      state.ready = false;
      showNotice(`${error.message} 未自动重试，请先刷新状态。`);
    } finally {
      state.sending = false;
      render();
      schedulePoll();
      if (restoreFocus && !document.activeElement?.id) get(restoreFocus)?.focus({preventScroll: true});
    }
  }

  function runSites(siteIds, execute) {
    return perform("/api/run", {site_ids: siteIds, execute}, "POST", execute
      ? "签到请求已交给后台；只有站点明确回执才会显示为已确认。"
      : "已请求只读查询，不会提交签到。结果未知时也不会补投。");
  }

  function patchSite(site, changes) {
    return perform(`/api/sites/${encodeURIComponent(site.id)}`, changes, "PATCH", "站点设置已保存；此操作不会发起签到或登录。");
  }

  async function setGroupEnabled(sites, next) {
    if (!state.ready || busy()) return;
    const targets = sites.filter((site) => site.enabled !== next);
    if (!targets.length) return;
    for (const site of targets) {
      try {
        await perform(`/api/sites/${encodeURIComponent(site.id)}`, {enabled: next}, "PATCH", null);
      } catch (error) {
        showNotice(`${site.name}：${error.message}`);
        break;
      }
    }
    showNotice(next
      ? `已请求启用 ${targets.length} 个站点；仅改变参与范围，不会立即签到。`
      : `已请求停用 ${targets.length} 个站点；已发出的签到不受影响。`, "info");
  }

  function askExecute(ids = null) {
    if (!state.ready || busy()) return;
    const sites = state.sites.filter((site) => canExecute(site) && (ids === null || ids.includes(site.id)));
    if (!sites.length) return;
    state.confirmation = {kind: "run", ids: sites.map((site) => site.id)};
    ui.dialogTitle.textContent = "确认实际签到";
    ui.dialogDescription.textContent = `即将向以下 ${sites.length} 个站点请求签到。搜索和筛选不会改变批量范围；已停用、未绑定、已确认和待核对站点不在此次范围内。`;
    ui.targets.replaceChildren(...sites.map((site) => node("li", "", site.name)));
    ui.safety.textContent = "这不是状态查询。后台会先核验账户与当天回执，再决定是否提交；结果未知不自动重投。部分站点时区尚未确认。";
    ui.confirm.textContent = "确认实际签到";
    ui.dialog.showModal();
  }
  function askLogin(site) {
    if (!state.ready || busy()) return;
    const daily = site.login_surface === "daily";
    state.confirmation = {kind: "login", id: site.id};
    ui.dialogTitle.textContent = daily ? "在日常浏览器中登录" : "在专用浏览器中登录";
    ui.dialogDescription.textContent = daily
      ? "点击继续后，会在你的日常浏览器中打开本机助手页。请用已有登录状态完成授权；未登录时按站点提示登录即可。"
      : "点击继续后，后台才会打开此工具专用的浏览器。请手动完成登录、授权、二次验证；不要登录成其他账户。";
    ui.targets.replaceChildren(node("li", "", `${site.name} · ${site.origin}`));
    ui.safety.textContent = daily
      ? "需先安装「Daily Checkin 登录助手」扩展（见 README）。凭证不写入页面或日志；身份核验与绑定流程与专用浏览器一致。"
      : "不会读取或复制日常 Chrome 配置。首次登录须以站点身份接口核验后绑定；已有绑定不允许换号。登录完成不等于签到完成，人工处理状态不会被隐藏。";
    ui.confirm.textContent = daily ? "打开日常浏览器" : "打开专用浏览器";
    ui.dialog.showModal();
  }
  function askDelete(site) {
    if (!state.ready || busy()) return;
    state.confirmation = {kind: "delete", id: site.id};
    ui.dialogTitle.textContent = "删除站点";
    ui.dialogDescription.textContent = "即将从本机删除以下站点，包括它的本地回执、冷却记录和站点设置。此操作不可恢复；不会访问该网站，也不会撤销已发出的签到。";
    ui.targets.replaceChildren(node("li", "", `${site.name} · ${site.origin}`));
    ui.safety.textContent = "此操作不可恢复。删除全部站点后重启服务，会自动恢复 17 个内置站点；导入过的站点需重新导入。删除期间如有后台任务运行会先被拒绝。";
    ui.confirm.textContent = "确认删除";
    ui.dialog.showModal();
  }

  ui.confirm.addEventListener("click", async () => {
    const confirmation = state.confirmation;
    state.confirmation = null;
    ui.dialog.close();
    if (!confirmation || !state.ready || busy()) return;
    if (confirmation.kind === "login") {
      await perform(`/api/sites/${encodeURIComponent(confirmation.id)}/login`, {}, "POST", "登录处理已请求。请在专用浏览器手动完成；也可随时取消并保留待处理状态。");
    } else if (confirmation.kind === "delete") {
      const stillPresent = state.sites.some((site) => site.id === confirmation.id);
      if (!stillPresent) {
        showNotice("站点已经不在本地清单中，无需删除。");
        return;
      }
      await perform(`/api/sites/${encodeURIComponent(confirmation.id)}`, undefined, "DELETE",
        "站点已删除。若为误删，可重新运行 init 或 import-backup 恢复对应元数据。");
    } else {
      const stillEligible = confirmation.ids.every((id) => state.sites.some((site) => site.id === id && canExecute(site)));
      if (!stillEligible) {
        showNotice("站点状态已变化，此次没有提交。请刷新后重新确认。");
        return;
      }
      await runSites(confirmation.ids, true);
    }
  });
  ui.cancel.addEventListener("click", () => { state.confirmation = null; ui.dialog.close(); });
  ui.dialog.addEventListener("cancel", () => { state.confirmation = null; });
  ui.dialog.addEventListener("close", () => { state.confirmation = null; });
  ui.search.addEventListener("input", render);
  ui.filter.addEventListener("change", render);
  ui.refresh.addEventListener("click", () => { ui.notice.hidden = true; return refresh(); });
  ui.checkAll.addEventListener("click", () => runSites(null, false));
  ui.executeAll.addEventListener("click", () => askExecute());
  ui.viewDashboard.addEventListener("click", () => { state.view = "dashboard"; render(); });
  ui.viewManage.addEventListener("click", () => { state.view = "manage"; render(); });
  ui.manageSearch.addEventListener("input", render);
  ui.manageRefresh.addEventListener("click", () => { ui.notice.hidden = true; return refresh(); });
  const TILES = [["tile-all", "all"], ["tile-confirmed", "confirmed"], ["tile-ready", "ready"],
    ["tile-attention", "attention"], ["tile-uncertain", "uncertain"], ["tile-disabled", "disabled"]];
  for (const [id, filterValue] of TILES) {
    const tile = get(id);
    if (!tile) continue;
    tile.dataset.filter = filterValue;
    tile.addEventListener("click", () => {
      if (tile.disabled) return;
      ui.filter.value = ui.filter.value === filterValue ? "all" : filterValue;
      render();
    });
  }
  for (const type of ["pointerdown", "keydown"]) {
    document.addEventListener(type, () => { state.lastInteraction = Date.now(); });
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopPolling();
      if (state.job.running) state.pollPaused = true;
    } else {
      render();
    }
  });
  refresh();
})();
