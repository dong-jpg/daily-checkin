"use strict";

(() => {
  const get = (id) => document.getElementById(id);
  const ui = {
    viewDashboard: get("view-dashboard"), viewManage: get("view-manage"),
    viewOverview: get("view-overview"),
    dashboardView: get("dashboard-view"), manageView: get("manage-view"),
    overviewView: get("overview-view"),
    ovDone: get("ov-done"), ovFailed: get("ov-failed"), ovPending: get("ov-pending"),
    ovReward: get("ov-reward"), ovDraws: get("ov-draws"), ovLotteryNet: get("ov-lottery-net"),
    ovList: get("ov-list"), ovCaption: get("ov-caption"),
    connection: get("connection-status"), connectionText: get("connection-text"),
    refresh: get("refresh"), checkAll: get("check-all"), executeAll: get("execute-all"),
    jobBanner: get("job-banner"), job: get("job-status"),
    search: get("search"), filter: get("status-filter"), updated: get("last-updated"),
    visible: get("visible-count"), list: get("site-list"),
    notice: get("notice"),
    empty: get("empty-state"), emptyTitle: get("empty-title"), emptyText: get("empty-description"),
    manageSearch: get("manage-search"), manageRefresh: get("manage-refresh"),
    manageVisible: get("manage-visible-count"), manageList: get("manage-list"),
    manageEmpty: get("manage-empty-state"), solver: get("solver-status"),
    dialog: get("action-dialog"), dialogTitle: get("dialog-title"),
    dialogDescription: get("dialog-description"), targets: get("dialog-targets"),
    safety: get("dialog-safety"), confirm: get("confirm-action"), cancel: get("cancel-action"),
  };
  const state = {
    csrfToken: null, sites: [], solver: {}, job: {running: false},
    ready: false, loading: false, sending: false, confirmation: null,
    timer: null, pollCount: 0, pollPaused: false, lastInteraction: Date.now(),
    collapsed: new Set(), view: "dashboard", expanded: new Set(),
  };
  const POLL_DELAY = 2500;
  const MAX_JOB_POLLS = 120;
  const IDLE_AFTER = 60000;

  const STATUS = {
    ready: ["可签到", "primary"], due: ["可签到", "primary"],
    success: ["已签到", "success"], already: ["已签到", "success"],
    needs_login: ["待登录", "attention"], needs_verification: ["需人工验证", "attention"],
    identity_mismatch: ["账户不匹配", "attention"], rate_limited: ["稍后重试", "attention"],
    unsupported: ["站点不支持", "neutral"], failed: ["失败", "error"],
    skipped: ["已跳过", "neutral"], pending: ["确认中", "uncertain"],
    uncertain: ["待核对", "uncertain"], unknown: ["待核对", "uncertain"],
  };
  const NEEDS_HUMAN = new Set(["needs_login", "needs_verification", "identity_mismatch", "unsupported"]);
  const GROUPS = [
    {key: "attention", title: "需要你处理", hint: "登录 / 验证 / 账户核对"},
    {key: "ready", title: "可以签到", hint: "已绑定且今日未确认"},
    {key: "uncertain", title: "待核对", hint: "结果未知，先查回执"},
    {key: "confirmed", title: "今日已签", hint: "按各站时区"},
    {key: "other", title: "其他", hint: "未查询或已跳过"},
    {key: "disabled", title: "已停用", hint: "不参与批量与计划任务"},
  ];

  class DisplayError extends Error {}

  const node = (tag, className, text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  };

  function showNotice(message, kind = "error") {
    ui.notice.textContent = message;
    ui.notice.dataset.kind = kind;
    ui.notice.hidden = false;
  }

  async function api(path, {method = "GET", body} = {}) {
    const headers = {Accept: "application/json"};
    if (method !== "GET") {
      if (!state.csrfToken) throw new DisplayError("会话尚未就绪，请刷新页面。");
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
        throw new DisplayError("服务返回了无法读取的结果，请刷新查询。");
      }
      if (!response.ok) {
        throw new DisplayError(typeof result?.detail === "string"
          ? result.detail : "请求未完成（HTTP " + response.status + "），请刷新查询。");
      }
      return result;
    } catch (error) {
      if (error instanceof DisplayError) throw error;
      throw new DisplayError("无法连接服务或请求超时。已发出的操作可能仍在进行，请刷新查询，不要重复签到。");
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
      return part("year") + "-" + part("month") + "-" + part("day");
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

  const fmt = (value) => {
    const n = Number(value);
    if (!Number.isFinite(n)) return "0";
    return String(Math.round(n * 100) / 100);
  };

  function todayLottery(site) {
    const report = site.lottery_report;
    if (report && typeof report === "object" && report.day === siteDay(site) && report.draws > 0) {
      return report;
    }
    return null;
  }

  function lotterySummary(report, day) {
    if (!report || report.day !== day || !report.draws) return "";
    const netFree = (report.won_free || 0) - (report.cost_free || 0);
    const netPaid = (report.won_paid || 0) - (report.cost_paid || 0);
    const parts = ["今日抽奖 " + report.draws + " 次",
      "净 " + (netFree >= 0 ? "+" : "") + fmt(netFree) + " 免费额度"];
    if (report.cost_paid || report.won_paid) {
      parts.push("余额 " + (netPaid >= 0 ? "+" : "") + fmt(netPaid));
    }
    if (report.won_activity) parts.push("活动奖 +" + fmt(report.won_activity));
    if (report.stopped === "error") parts.push("中断：" + (report.error || "未知原因"));
    return parts.join(" · ");
  }

  function canExecute(site) {
    const recent = currentRunResult(site);
    return site.enabled && site.bound && !isUnresolved(site) && !isConfirmed(site)
      && !NEEDS_HUMAN.has(site.last_result?.state) && site.last_result?.state !== "rate_limited"
      && (!recent || ["due", "ready", "failed"].includes(recent.state));
  }

  function statusFor(site) {
    if (isUnresolved(site)) return Object.hasOwn(STATUS, site.last_result.state)
      ? STATUS[site.last_result.state] : ["待核对", "uncertain"];
    if (!site.bound) return STATUS.needs_login;
    const raw = site.last_result?.state;
    if (!raw) return ["未查询", "neutral"];
    if (["success", "already"].includes(raw) && !isConfirmed(site)) return ["上次已签", "neutral"];
    return STATUS[raw] || ["待核对", "uncertain"];
  }

  function matches(site) {
    const query = ui.search.value.trim().toLocaleLowerCase();
    if (query && !(site.name + " " + site.origin).toLocaleLowerCase().includes(query)) return false;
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

  function busy() {
    return state.sending || state.loading || state.job.running;
  }

  function button(site, action, text, className, handler, disabled = false) {
    const control = node("button", "btn " + className, text);
    control.type = "button";
    control.dataset.action = action;
    if (site) control.id = site.id + "-" + action;
    control.disabled = !state.ready || busy() || disabled;
    if (site) control.setAttribute("aria-label", site.name + "：" + text);
    control.addEventListener("click", handler);
    return control;
  }

  function enabledSwitch(site, idSuffix, onChange) {
    const label = node("label", "switch");
    const input = node("input");
    input.type = "checkbox";
    input.id = site.id + "-" + idSuffix;
    input.dataset.action = "enabled";
    input.checked = Boolean(site.enabled);
    input.disabled = !state.ready || busy();
    input.setAttribute("aria-label", site.name + "：启用（参与批量与计划任务）");
    input.addEventListener("change", () => onChange(input.checked));
    label.append(input, node("span", "track"));
    return label;
  }

  const PREFS = {
    login_method: ["登录方式", [["manual", "手动登录"], ["linuxdo", "LinuxDO"], ["github", "GitHub"], ["rainyun-auto", "雨云密码"], ["sub2api-auto", "账号密码·sub2api"]]],
    login_surface: ["登录浏览器", [["dedicated", "专用浏览器"], ["daily", "日常浏览器 · 助手"]]],
    solver: ["验证服务", [["none", "不使用"], ["solverq", "SolverQ"], ["pigeon", "Pigeon"]]],
  };
  // 抽奖只在 sub2api 家族存在，其余站点不显示这一行。
  const LOTTERY_PREF = ["每日抽奖", [["off", "不抽"], ["bonus", "仅赠送次数"],
    ["free", "优先用免费额度"], ["paid", "可用余额"]]];

  function prefRow(site, key, labelText, choices) {
    const row = node("div", "pref-row");
    const label = node("label", "", labelText);
    const select = node("select");
    select.id = site.id + "-" + key;
    label.htmlFor = select.id;
    select.dataset.action = key;
    select.setAttribute("aria-label", site.name + "：" + labelText);
    for (const [value, text] of choices) {
      const option = node("option", "", text);
      option.value = value;
      select.append(option);
    }
    select.value = site[key];
    select.disabled = !state.ready || busy();
    select.addEventListener("change", () => patchSite(site, {[key]: select.value}));
    row.append(label, select);
    return row;
  }

  function renderSite(site) {
    const card = node("article", "site-card");
    card.dataset.siteId = site.id;
    card.dataset.group = groupOf(site);
    const [label, tone] = statusFor(site);
    card.dataset.tone = tone;

    const head = node("div", "card-head");
    const main = node("div", "card-head-main");
    const title = node("h3", "card-title", site.name);
    title.id = site.id + "-name";
    card.setAttribute("aria-labelledby", title.id);
    main.append(title, node("span", "card-origin", site.origin));
    head.append(main, enabledSwitch(site, "enabled", (value) => patchSite(site, {enabled: value})));

    const chips = node("div", "chips");
    const chip = node("span", "chip", label);
    chip.dataset.tone = tone;
    chips.append(chip);
    if (!site.enabled) chips.append(node("span", "chip", "已停用"));
    if (!site.timezone_verified) chips.append(node("span", "chip", "时区未确认"));
    if (site.last_result?.day) chips.append(node("span", "card-day", "记录 " + site.last_result.day));

    const body = node("div", "card-body");
    body.append(chips, node("p", "card-message", site.last_result?.message
      || (!site.bound ? "先登录一次，核验并绑定账户。"
        : NEEDS_HUMAN.has(site.last_result?.state) ? "需要人工登录或验证。"
        : isUnresolved(site) ? "结果未知，先查询回执核对。"
        : "点击「查询」获取最新状态。")));
    const reward = site.last_result?.reward;
    if (typeof reward === "number" && Number.isFinite(reward)) {
      body.append(node("p", "card-reward", "+" + reward + " " + (site.last_result.reward_unit || "quota")));
    }
    const lotteryLine = lotterySummary(site.lottery_report, siteDay(site));
    if (lotteryLine) body.append(node("p", "card-lottery", lotteryLine));
    const recent = currentRunResult(site);
    if (recent) {
      const [runLabel] = Object.hasOwn(STATUS, recent.state) ? STATUS[recent.state] : STATUS.unknown;
      const transient = node("p", "card-recent", "本次：" + runLabel + (recent.message ? " · " + recent.message : ""));
      transient.dataset.resultSource = "job";
      body.append(transient);
    }

    const actions = node("div", "card-actions");
    actions.append(
      button(site, "login", "登录 / 处理", "warn sm", () => askLogin(site)),
      button(site, "status", "查询", "ghost sm", () => runSites([site.id], false), !site.enabled),
      button(site, "execute", isUnresolved(site) ? "待核对" : "签到", "primary", () => askExecute([site.id]), !canExecute(site)),
    );
    const settings = button(site, "settings", "设置", "ghost sm", () => {
      const open = !panel.hidden;
      panel.hidden = open;
      settings.setAttribute("aria-expanded", String(!open));
      if (!open) state.expanded.add(site.id); else state.expanded.delete(site.id);
    });
    settings.setAttribute("aria-expanded", String(state.expanded.has(site.id)));

    const panel = node("div", "card-settings");
    panel.hidden = !state.expanded.has(site.id);
    for (const [key, [labelText, choices]] of Object.entries(PREFS)) {
      panel.append(prefRow(site, key, labelText, choices));
    }
    if (site.family === "sub2api") {
      const [labelText, choices] = LOTTERY_PREF;
      panel.append(prefRow(site, "lottery", labelText, choices));
    }

    card.append(head, body, actions, settings, panel);
    return card;
  }

  function renderGroup(group, sites) {
    if (!sites.length) return null;
    const section = node("section", "site-group");
    section.dataset.group = group.key;
    const collapsed = state.collapsed.has(group.key);
    const head = node("div", "group-head");
    const toggle = node("button", "group-toggle");
    toggle.type = "button";
    toggle.dataset.action = "collapse";
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.append(node("span", "group-caret", collapsed ? "▸" : "▾"),
      node("span", "", group.title),
      node("span", "group-count", String(sites.length)),
      node("span", "group-hint", group.hint));
    toggle.addEventListener("click", () => {
      if (collapsed) state.collapsed.delete(group.key);
      else state.collapsed.add(group.key);
      render();
    });
    head.append(toggle);
    const batch = node("div", "group-batch");
    if (group.key === "disabled") {
      const enable = button(null, "batch-enable", "全部启用", "ghost sm", () => setGroupEnabled(sites, true));
      enable.id = "batch-enable-" + group.key;
      batch.append(enable);
    } else {
      const enable = button(null, "batch-enable", "全部启用", "ghost sm", () => setGroupEnabled(sites, true));
      const disable = button(null, "batch-disable", "全部停用", "ghost sm", () => setGroupEnabled(sites, false));
      enable.id = "batch-enable-" + group.key;
      disable.id = "batch-disable-" + group.key;
      batch.append(enable, disable);
    }
    head.append(batch);
    section.append(head);
    if (!collapsed) {
      const grid = node("div", "card-grid");
      grid.append(...sites.map(renderSite));
      section.append(grid);
    }
    return section;
  }

  function renderManageCard(site) {
    const card = node("article", "manage-card");
    card.dataset.siteId = site.id;
    const head = node("div", "card-head");
    const main = node("div", "card-head-main");
    const title = node("h3", "card-title", site.name);
    title.id = site.id + "-manage-name";
    card.setAttribute("aria-labelledby", title.id);
    main.append(title, node("span", "card-origin", site.origin));
    head.append(main, enabledSwitch(site, "manage-enabled", (value) => patchSite(site, {enabled: value})));

    const meta = node("div", "manage-meta");
    const boundChip = node("span", "chip", site.bound ? "已绑定" : "未绑定");
    boundChip.dataset.tone = site.bound ? "success" : "attention";
    meta.append(boundChip);
    if (!site.enabled) meta.append(node("span", "chip", "已停用"));
    meta.append(node("span", "chip", site.source === "builtin" ? "内置" : "导入"));

    const actions = node("div", "manage-actions");
    actions.append(node("span", "grow"),
      button(site, "delete", "删除", "danger sm", () => askDelete(site)));
    card.append(head, meta, actions);
    return card;
  }

  function renderOvRow(entry) {
    const row = node("div", "ov-row");
    row.dataset.kind = entry.kind;
    const head = node("div", "ov-row-head");
    head.append(node("span", "ov-name", entry.site.name), node("span", "card-origin", entry.site.origin));
    const line = node("p", "ov-line");
    if (entry.kind === "done") {
      const reward = entry.result.reward;
      line.textContent = "签到成功" + (typeof reward === "number" && Number.isFinite(reward)
        ? " · +" + fmt(reward) + " " + (entry.result.reward_unit || "quota") : "");
    } else if (entry.kind === "failed") {
      line.textContent = "签到失败 · " + (entry.result.message || "站点没有给出原因");
    } else if (entry.result?.day && entry.result.day !== siteDay(entry.site)) {
      // The receipt is from an earlier day: show what it was, not its message,
      // which would claim today's check-in as confirmed.
      const doneLast = ["success", "already"].includes(entry.result.state);
      line.textContent = "上次 " + entry.result.day + " · "
        + (doneLast ? "已签到" : (entry.result.message || "未完成"));
    } else {
      line.textContent = "今日未确认 · " + (entry.result?.message || "尚未查询");
    }
    row.append(head, line);
    if (entry.report) {
      row.append(node("p", "ov-lottery", lotterySummary(entry.report, entry.report.day)));
    }
    return row;
  }

  function renderOverview() {
    const entries = [];
    let done = 0, failed = 0, pending = 0, draws = 0;
    // Rewards keep their original unit; different units are never summed.
    const rewardByUnit = new Map();
    let netFree = 0, netPaid = 0, hasLottery = false, lotteryBroken = false;
    for (const site of state.sites) {
      if (!site.enabled) continue;
      const result = site.last_result;
      const today = Boolean(result && result.day === siteDay(site));
      const report = todayLottery(site);
      let kind;
      if (today && ["success", "already"].includes(result.state)) {
        kind = "done";
        done += 1;
        if (typeof result.reward === "number" && Number.isFinite(result.reward)) {
          const unit = result.reward_unit || "quota";
          rewardByUnit.set(unit, (rewardByUnit.get(unit) || 0) + result.reward);
        }
      } else if (today && result.state === "failed") {
        kind = "failed";
        failed += 1;
      } else {
        kind = "pending";
        pending += 1;
      }
      if (report) {
        hasLottery = true;
        draws += report.draws;
        netFree += (report.won_free || 0) - (report.cost_free || 0);
        netPaid += (report.won_paid || 0) - (report.cost_paid || 0);
        lotteryBroken = lotteryBroken || report.stopped === "error";
      }
      entries.push({site, kind, result, report});
    }
    const ready = state.ready || state.sites.length > 0;
    const num = (value) => (ready ? String(value) : "—");
    ui.ovDone.textContent = num(done);
    ui.ovFailed.textContent = num(failed);
    ui.ovPending.textContent = num(pending);
    const rewardParts = [...rewardByUnit].map(([unit, sum]) => "+" + fmt(sum) + " " + unit);
    ui.ovReward.textContent = ready ? (rewardParts.length ? rewardParts.join(" · ") : "+0") : "—";
    ui.ovDraws.textContent = num(draws);
    const netParts = [];
    if (hasLottery) {
      netParts.push((netFree >= 0 ? "+" : "") + fmt(netFree) + " 免费");
      if (netPaid) netParts.push((netPaid >= 0 ? "+" : "") + fmt(netPaid) + " 余额");
    }
    if (lotteryBroken) netParts.push("有中断");
    ui.ovLotteryNet.textContent = ready ? (netParts.length ? netParts.join(" · ") : "0") : "—";
    ui.ovCaption.textContent = entries.length
      ? "共 " + entries.length + " 个启用站点" : "没有启用的站点";
    ui.ovList.replaceChildren(...entries.map(renderOvRow));
  }

  function renderManage() {
    const query = ui.manageSearch.value.trim().toLocaleLowerCase();
    const visible = state.sites.filter((site) =>
      !query || (site.name + " " + site.origin).toLocaleLowerCase().includes(query));
    ui.manageList.replaceChildren(...visible.map(renderManageCard));
    ui.manageList.setAttribute("aria-busy", String(state.loading));
    ui.manageVisible.textContent = state.sites.length
      ? "显示 " + visible.length + " / " + state.sites.length + " 个站点" : "本地站点清单";
    ui.manageEmpty.hidden = visible.length > 0 || state.loading || !state.ready;
  }

  function render() {
    const focused = document.activeElement?.id;
    ui.viewDashboard.setAttribute("aria-selected", String(state.view === "dashboard"));
    ui.viewManage.setAttribute("aria-selected", String(state.view === "manage"));
    ui.viewOverview.setAttribute("aria-selected", String(state.view === "overview"));
    ui.dashboardView.hidden = state.view !== "dashboard";
    ui.manageView.hidden = state.view !== "manage";
    ui.overviewView.hidden = state.view !== "overview";

    const visible = state.sites.filter(matches);
    const grouped = new Map(GROUPS.map((group) => [group.key, []]));
    for (const site of visible) grouped.get(groupOf(site)).push(site);
    ui.list.replaceChildren(...GROUPS
      .map((group) => renderGroup(group, grouped.get(group.key)))
      .filter(Boolean));
    ui.list.setAttribute("aria-busy", String(state.loading));

    const ready = state.ready || state.sites.length > 0;
    const num = (value) => (ready ? value : "—");
    get("site-count").textContent = num(state.sites.length);
    get("done-count").textContent = num(state.sites.filter(isConfirmed).length);
    get("attention-count").textContent = num(state.sites.filter((site) =>
      !site.bound || isUnresolved(site) || NEEDS_HUMAN.has(site.last_result?.state)).length);
    get("ready-count").textContent = num(state.sites.filter(canExecute).length);
    get("uncertain-count").textContent = num(state.sites.filter(isUnresolved).length);
    get("disabled-count").textContent = num(state.sites.filter((site) => !site.enabled).length);

    ui.visible.textContent = state.sites.length
      ? "显示 " + visible.length + " / " + state.sites.length + " 个站点" : "本地站点清单";
    ui.empty.hidden = visible.length > 0 || state.loading || !state.ready;
    ui.emptyTitle.textContent = state.sites.length ? "没有匹配的站点" : "从本地清单开始";
    ui.emptyText.textContent = state.sites.length
      ? "换个关键词或状态筛选试试。"
      : "请先运行 python -m daily_checkin init，或用 import-backup 导入元数据。";

    ui.refresh.disabled = state.loading || state.sending;
    ui.checkAll.disabled = !state.ready || busy() || !state.sites.some((site) => site.enabled);
    ui.executeAll.disabled = !state.ready || busy() || !state.sites.some(canExecute);

    ui.connection.dataset.state = state.ready ? "ok" : (state.loading ? "loading" : "error");
    ui.connectionText.textContent = state.ready ? "已连接" : (state.loading ? "连接中" : "未连接");

    ui.job.dataset.running = String(Boolean(state.job.running));
    ui.jobBanner.hidden = !state.job.running && !state.job.error;
    ui.job.textContent = state.job.running
      ? (state.pollPaused
        ? "后台任务可能仍在进行；自动刷新已暂停，点击「刷新」查看。"
        : state.job.kind === "login"
          ? "等待专用浏览器完成登录，请勿重复操作…"
          : "正在处理站点（已完成 " + state.job.results.length + " 个）…")
      : (state.job.error || "当前没有界面任务。");
    renderManage();
    renderOverview();
    if (focused) get(focused)?.focus({preventScroll: true});
  }

  function renderSolver() {
    const configured = (name) => state.solver[name + "_configured"] ? "已配置" : "未配置";
    ui.solver.textContent = "SolverQ：" + configured("solverq") + "；Pigeon：" + configured("pigeon")
      + "。默认不使用，密钥仅从环境变量读取。";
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
        ui.updated.textContent = "更新于 " + new Date().toLocaleTimeString("zh-CN", {hour12: false});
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
        if (typeof data.csrf_token !== "string" || !data.csrf_token) {
          throw new DisplayError("服务未提供有效会话，请重启后刷新。");
        }
        state.csrfToken = data.csrf_token;
        state.solver = data.solver || {};
        renderSolver();
      }
      const [data, job] = await Promise.all([api("/api/sites"), api("/api/job")]);
      if (!Array.isArray(data.sites) || typeof job.running !== "boolean") {
        throw new DisplayError("记录格式不正确，请检查服务版本。");
      }
      state.sites = data.sites;
      state.job = job;
      state.ready = Boolean(state.csrfToken);
      ui.updated.textContent = "更新于 " + new Date().toLocaleTimeString("zh-CN", {hour12: false});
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
      showNotice(error.message + " 未自动重试，请先刷新状态。");
    } finally {
      state.sending = false;
      render();
      schedulePoll();
      if (restoreFocus && !document.activeElement?.id) get(restoreFocus)?.focus({preventScroll: true});
    }
  }

  function runSites(siteIds, execute) {
    return perform("/api/run", {site_ids: siteIds, execute}, "POST", execute
      ? "签到请求已交给后台；站点明确回执后才会显示为已签到。"
      : "已请求只读查询，不会提交签到。");
  }

  function patchSite(site, changes) {
    return perform("/api/sites/" + encodeURIComponent(site.id), changes, "PATCH",
      "站点设置已保存。");
  }

  async function setGroupEnabled(sites, next) {
    if (!state.ready || busy()) return;
    const targets = sites.filter((site) => site.enabled !== next);
    if (!targets.length) return;
    for (const site of targets) {
      try {
        await perform("/api/sites/" + encodeURIComponent(site.id), {enabled: next}, "PATCH", null);
      } catch (error) {
        showNotice(site.name + "：" + error.message);
        break;
      }
    }
    showNotice(next
      ? "已启用 " + targets.length + " 个站点；仅改变参与范围，不会立即签到。"
      : "已停用 " + targets.length + " 个站点；已发出的签到不受影响。", "info");
  }

  function askExecute(ids = null) {
    if (!state.ready || busy()) return;
    const sites = state.sites.filter((site) => canExecute(site) && (ids === null || ids.includes(site.id)));
    if (!sites.length) return;
    state.confirmation = {kind: "run", ids: sites.map((site) => site.id)};
    ui.dialogTitle.textContent = "签到 " + sites.length + " 个站点";
    ui.dialogDescription.textContent = "后台会先核验账户与当日回执，再决定是否提交；结果未知不会自动重投。";
    ui.targets.replaceChildren(...sites.map((site) => node("li", "", site.name)));
    ui.safety.textContent = "这是实际签到，不只是查询。已停用、未绑定、已签到的站点不在范围内。";
    ui.confirm.textContent = "确认签到";
    ui.dialog.showModal();
  }

  function askLogin(site) {
    if (!state.ready || busy()) return;
    const daily = site.login_surface === "daily";
    state.confirmation = {kind: "login", id: site.id};
    ui.dialogTitle.textContent = daily ? "在日常浏览器中登录" : "在专用浏览器中登录";
    ui.dialogDescription.textContent = daily
      ? "继续后会在日常浏览器打开助手页，用已有登录状态完成授权。"
      : "继续后会打开工具专用浏览器，请手动完成登录与验证；不要登录成其他账户。";
    ui.targets.replaceChildren(node("li", "", site.name + " · " + site.origin));
    ui.safety.textContent = daily
      ? "需先安装「Daily Checkin 登录助手」扩展。"
      : "不读取日常浏览器配置；身份核验后绑定，已有绑定不允许换号。";
    ui.confirm.textContent = daily ? "打开日常浏览器" : "打开专用浏览器";
    ui.dialog.showModal();
  }

  function askDelete(site) {
    if (!state.ready || busy()) return;
    state.confirmation = {kind: "delete", id: site.id};
    ui.dialogTitle.textContent = "删除站点";
    ui.dialogDescription.textContent = "将从本机删除该站点的元数据、回执与设置。不可恢复，但不会访问网站。";
    ui.targets.replaceChildren(node("li", "", site.name + " · " + site.origin));
    ui.safety.textContent = "删除不可恢复；删除全部站点后重启服务会恢复内置站点，导入过的站点需重新导入。";
    ui.confirm.textContent = "确认删除";
    ui.dialog.showModal();
  }

  ui.confirm.addEventListener("click", async () => {
    const confirmation = state.confirmation;
    state.confirmation = null;
    ui.dialog.close();
    if (!confirmation || !state.ready || busy()) return;
    if (confirmation.kind === "login") {
      await perform("/api/sites/" + encodeURIComponent(confirmation.id) + "/login", {}, "POST",
        "登录已请求，请在打开的浏览器窗口完成。");
    } else if (confirmation.kind === "delete") {
      const stillPresent = state.sites.some((site) => site.id === confirmation.id);
      if (!stillPresent) {
        showNotice("站点已经不在清单中，无需删除。");
        return;
      }
      await perform("/api/sites/" + encodeURIComponent(confirmation.id), undefined, "DELETE",
        "站点已删除。误删可用 init 或 import-backup 恢复元数据。");
    } else {
      const stillEligible = confirmation.ids.every((id) =>
        state.sites.some((site) => site.id === id && canExecute(site)));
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
  ui.viewOverview.addEventListener("click", () => { state.view = "overview"; render(); });
  ui.manageSearch.addEventListener("input", render);
  ui.manageRefresh.addEventListener("click", () => { ui.notice.hidden = true; return refresh(); });

  for (const [id, filterValue] of [["tile-all", "all"], ["tile-confirmed", "confirmed"],
    ["tile-ready", "ready"], ["tile-attention", "attention"], ["tile-uncertain", "uncertain"],
    ["tile-disabled", "disabled"]]) {
    const tile = get(id);
    if (!tile) continue;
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
