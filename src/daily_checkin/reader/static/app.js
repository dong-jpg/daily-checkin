"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const MAX_POLL_FAILURES = 3;
  const POLL_DELAY = 4000;
  const activeStates = new Set(["reading", "diagnosing", "settling", "resting", "paused", "stopping", "recovering"]);
  const resumable = new Set(["paused", "interrupted", "uncertain", "needs_user", "cooldown"]);
  const stateLabels = {
    reading: "阅读中", diagnosing: "诊断中", settling: "等待证据确认", resting: "按预算休息",
    paused: "已暂停", stopping: "正在结束", stopped: "已结束", completed: "本次已完成",
    interrupted: "任务已中断", uncertain: "等待确认", cooldown: "限制冷却中",
    needs_user: "需要手动处理", recovering: "正在恢复",
  };
  const reasonLabels = {
    user_pause: "您已暂停任务", user_stop: "您已结束任务", deadline: "已到本次截止时间",
    daily_budget: "今日活跃预算已用尽", post_budget: "已到帖子数量上限", queue_empty: "暂无待处理主题",
    reading_uncertain: "阅读证据不足", marker_unsupported: "页面标记不受支持", adapter_unsupported: "站点适配未验证",
    identity_unknown: "账号身份尚未确认", identity_mismatch: "账号与绑定身份不一致", needs_login: "请在专用浏览器中登录",
    forbidden: "访问被拒绝", bad_csrf: "请求验证失败", challenge: "站点需要人工验证",
    rate_limited: "站点要求降低访问频率", read_only: "站点处于只读模式", server_error: "站点服务异常",
    network_error: "网络连接异常", response_unsupported: "响应格式不受支持", invalid_request: "操作参数不符合要求",
    visibility_hidden: "页面当前不可见", browser_closed: "专用浏览器已关闭", browser_disconnected: "浏览器连接已断开",
    browser_missing: "未找到可用的 Edge 或 Chrome", browser_start_failed: "浏览器未能启动",
    browser_unresponsive: "浏览器暂未响应", manual_close_required: "请手动关闭占用配置目录的浏览器",
    recovery_exhausted: "本次自动恢复额度已用尽", recovery_failed: "恢复未成功，请手动检查",
    clock_rollback: "系统时间回退，需要重新检查", interrupted: "任务被中断，不会自动继续",
    invalid_options: "请检查阅读预算与分类设置", invalid_action: "当前操作不受支持", busy: "已有操作正在进行",
    not_running: "当前没有可操作的运行任务", profile_locked: "专用配置目录被占用",
    cooldown_active: "访问限制仍然生效", summary_unavailable: "账号汇总暂不可用",
    summary_throttled: "两次账号汇总核对需间隔至少 60 秒", origin_not_allowed: "本地请求来源不被允许",
    internal_error: "本地服务未完成操作，请查看诊断记录",
  };
  const kindLabels = {
    observed: "页面观察", acknowledged: "响应确认", uncertain: "待确认", restriction: "访问限制",
    visibility: "可见性变化", network_error: "网络异常",
  };
  let token = null;
  let status = {};
  let connected = false;
  let commandBusy = false;
  let bootstrapBusy = false;
  let pollPromise = null;
  let pollTimer = null;
  let pollFailures = 0;
  let pollStopped = false;
  let pageClosed = false;
  let lastEventSignature = null;

  function setText(id, value) { $(id).textContent = value; }
  function finite(value) { return typeof value === "number" && Number.isFinite(value); }
  function numberText(value) {
    if (!finite(value)) return "--";
    return value.toLocaleString("zh-CN", { maximumFractionDigits: 1 });
  }
  function duration(value) {
    if (!finite(value) || value < 0) return "--";
    const total = Math.floor(value);
    const minutes = Math.floor(total / 60);
    const seconds = String(total % 60).padStart(2, "0");
    return `${minutes}:${seconds}`;
  }
  function timestamp(value) {
    if (!finite(value) || value < 0) return "--";
    const date = new Date(value * 1000);
    if (!Number.isFinite(date.getTime())) return "--";
    return date.toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
  }
  function reasonText(value) { return reasonLabels[value] || "原因未确认"; }
  function notice(message, error = false) {
    setText("notice", message);
    $("notice").classList.toggle("error", error);
  }
  function badge(id, label, tone = "") {
    setText(id, label);
    $(id).className = `badge ${tone}`;
  }

  async function fetchJSON(path, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(path, {
        credentials: "same-origin", cache: "no-store", ...options, signal: controller.signal,
      });
      const data = await response.json();
      if (!response.ok) {
        const error = new Error("local_request_failed");
        const candidate = data && (data.error || data.code || data.detail);
        error.code = typeof candidate === "string" && Object.hasOwn(reasonLabels, candidate) ? candidate : "internal_error";
        error.httpStatus = response.status;
        throw error;
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) throw new Error("invalid_local_response");
      return data;
    } finally {
      clearTimeout(timeout);
    }
  }

  function updateControls() {
    const run = status.run || {};
    const running = activeStates.has(run.state);
    const restricted = status.restriction !== null;
    const diagnosing = run.state === "diagnosing" || (running && ["diagnose", "diagnostic"].includes(run.mode));
    const open = status.browser_open === true;
    const ready = Boolean(token) && connected && !commandBusy && !bootstrapBusy;
    const until = status.restriction && status.restriction.until;
    const canRecheck = !finite(until) || until <= Date.now() / 1000;
    const enabled = {
      login: !running && !restricted,
      bind: open && !running && !restricted,
      diagnose: open && Boolean(status.identity) && !running && !restricted,
      start: !running && !restricted && Boolean(status.identity) && status.adapter_validated === true,
      pause: ["reading", "settling", "resting", "recovering"].includes(run.state),
      resume: resumable.has(run.state) && run.mode === "reading" && !restricted,
      stop: Boolean(run.id) && !["stopped", "completed", "interrupted"].includes(run.state),
      close: open,
      refresh_summary: open && Boolean(status.identity) && !restricted && !diagnosing,
      recheck: !running && canRecheck && (!status.restriction || status.restriction.eligible !== false),
      diagnostic_refresh: open && (!running || diagnosing) && !restricted,
      diagnostic_new_tab: open && (!running || diagnosing) && !restricted,
      diagnostic_restart: open && (!running || diagnosing) && !restricted,
    };
    document.querySelectorAll("[data-action]").forEach((button) => {
      button.disabled = !ready || !enabled[button.dataset.action];
    });
    $("options-fields").disabled = running || commandBusy;
    $("retry-local").disabled = bootstrapBusy || commandBusy || Boolean(pollPromise);
  }

  function renderRestriction() {
    const restriction = status.restriction;
    if (restriction === null) {
      setText("restriction-state", "当前没有已记录的访问限制；仍须尊重站点响应。");
    } else if (restriction && typeof restriction === "object") {
      const until = finite(restriction.until) ? `冷却截止 ${timestamp(restriction.until)}` : "需要手动处理";
      setText("restriction-state", `${reasonText(restriction.reason)} · ${until}。到期不会自动解除，请重新检查。`);
    } else {
      setText("restriction-state", "访问限制：未确认");
    }
  }

  function renderEvents(events) {
    const items = Array.isArray(events) ? events.filter((event) => event && typeof event === "object").slice(-100).reverse() : [];
    const signature = JSON.stringify(items);
    if (signature === lastEventSignature) return;
    lastEventSignature = signature;
    const list = $("events");
    list.replaceChildren();
    if (!items.length) {
      const empty = document.createElement("li");
      empty.className = "empty-state";
      empty.textContent = "暂无本地证据记录；这不代表任何阅读已被确认。";
      list.append(empty);
      return;
    }
    for (const event of items) {
      const row = document.createElement("li");
      const time = document.createElement("time");
      time.textContent = timestamp(event.at);
      const body = document.createElement("div");
      const title = document.createElement("p");
      title.textContent = `${kindLabels[event.kind] || "未确认事件"}${event.reason ? ` · ${reasonText(event.reason)}` : ""}`;
      const detail = document.createElement("small");
      const posts = Array.isArray(event.post_numbers) ? event.post_numbers.filter((value) => Number.isSafeInteger(value) && value > 0).map(String).join(", ") : "";
      const visibility = { visible: "可见", hidden: "隐藏", unknown: "未确认" }[event.visibility] || "未确认";
      detail.textContent = `主题 ${numberText(event.topic_id)} · 帖子 ${posts || "--"} · HTTP ${numberText(event.status)} · 页面${visibility}`;
      body.append(title, detail);
      row.append(time, body);
      list.append(row);
    }
  }

  function render() {
    const run = status.run || {};
    const counts = status.counts || {};
    const summary = status.summary || {};
    const metrics = summary.metrics || {};
    const identity = status.identity || {};
    badge("connection-state", "本地服务已连接", "good");
    setText("adapter-state", status.adapter_validated === true ? "适配器已通过本地验证" : "适配器未验证 · 不可确认阅读");
    $("adapter-state").style.color = status.adapter_validated === true ? "var(--teal)" : "var(--amber)";
    setText("identity-name", typeof identity.username === "string" ? identity.username : "未确认");
    setText("identity-id", numberText(identity.user_id));
    setText("browser-state", status.browser_open === true ? "已打开" : status.browser_open === false ? "未打开" : "未确认");
    const state = stateLabels[run.state] || (status.run === null ? "尚无运行任务" : "状态未确认");
    badge("run-state", state, ["uncertain", "cooldown", "needs_user", "interrupted"].includes(run.state) ? "caution" : "");
    setText("run-heading", activeStates.has(run.state) ? "守住这一次的阅读边界。" : "先确认，再开始。");
    setText("run-id", typeof run.id === "string" || finite(run.id) ? String(run.id) : "--");
    const modes = { reading: "阅读模式", read: "阅读模式", diagnosing: "被动诊断", diagnostic: "被动诊断", diagnose: "被动诊断" };
    setText("run-mode", modes[run.mode] || "模式未确认");
    setText("run-reason", run.reason ? reasonText(run.reason) : "尚无已确认的任务原因");
    setText("active-seconds", duration(run.active_seconds));
    setText("active-today", duration(status.active_today));
    setText("restart-count", numberText(run.restart_count));
    setText("run-deadline", timestamp(run.deadline));
    setText("time-remaining", finite(run.deadline) && activeStates.has(run.state) ? duration(Math.max(0, run.deadline - Date.now() / 1000)) : "--");
    setText("observed-count", numberText(counts.observed));
    setText("acknowledged-count", numberText(counts.acknowledged));
    setText("uncertain-count", numberText(counts.uncertain));
    setText("summary-posts", numberText(metrics.posts_read_count));
    setText("summary-topics", numberText(metrics.topics_entered));
    setText("summary-time", finite(metrics.time_read) ? `${numberText(metrics.time_read / 60)} 分钟` : "--");
    setText("summary-at", timestamp(summary.fetched_at));
    const delta = status.account_delta;
    if (delta && delta.attribution === "account" && delta.metrics) {
      const change = delta.metrics;
      setText("account-delta", `帖子 ${numberText(change.posts_read_count)} / 主题 ${numberText(change.topics_entered)} / 阅读秒数 ${numberText(change.time_read)}；${timestamp(delta.from_at)} → ${timestamp(delta.to_at)}`);
    } else {
      setText("account-delta", "未确认 · 需要同一账号的两次有效汇总");
    }
    renderRestriction();
    renderEvents(status.events);
    setText("last-updated", `本地同步 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`);
    updateControls();
  }

  function readOptions() {
    if (!$("run-options").reportValidity()) return null;
    function seconds(id) {
      const minutes = Number($(id).value);
      if (!Number.isSafeInteger(minutes) || minutes < 1 || minutes > 1440) throw new Error("invalid_options");
      return minutes * 60;
    }
    const source = $("source").value;
    if (!["latest", "unread"].includes(source)) throw new Error("invalid_options");
    const rawIds = $("category-ids").value.trim();
    const pieces = rawIds ? rawIds.split(",").map((value) => value.trim()) : [];
    if (pieces.some((value) => !/^[1-9]\d*$/.test(value))) throw new Error("invalid_options");
    const categoryIds = pieces.map(Number);
    if (categoryIds.length > 100 || categoryIds.some((value) => !Number.isSafeInteger(value)) || new Set(categoryIds).size !== categoryIds.length) throw new Error("invalid_options");
    return {
      max_run_seconds: seconds("run-minutes"), rest_after_seconds: seconds("rest-after-minutes"),
      rest_seconds: seconds("rest-minutes"), daily_budget_seconds: seconds("daily-minutes"),
      max_posts: null, source, category_ids: categoryIds, dwell_seconds: 3,
    };
  }

  function confirmAction(action, payload) {
    if (action === "start") {
      const options = payload.options;
      return window.confirm(`确认开始有限阅读？\n\n本次时限 ${options.max_run_seconds / 60} 分钟（包含等待、休息与恢复）。\n活跃 ${options.rest_after_seconds / 60} 分钟后休息 ${options.rest_seconds / 60} 分钟；每日活跃预算 ${options.daily_budget_seconds / 60} 分钟。\n\n此操作会访问站点，必要时打开专用浏览器。不保证阅读计入账号；遇到限制将停止或等待，不会绕过。`);
    }
    if (action === "login" || action === "diagnostic_restart" || action === "diagnostic_new_tab") {
      return window.confirm("此操作将打开、重启专用浏览器或新建诊断标签页，并可能访问站点。不会开始自动阅读，也不会绕过现有访问限制。确认继续？");
    }
    if (status.browser_open !== true && ["diagnose", "resume", "recheck", "diagnostic_refresh", "refresh_summary"].includes(action)) {
      return window.confirm("专用浏览器当前未确认打开。此操作可能重新打开浏览器并访问站点；继续阅读仍受原有预算和截止时间约束。确认继续？");
    }
    return true;
  }

  async function sendAction(action) {
    if (!token || !connected || commandBusy) return;
    let payload = {};
    try {
      if (action === "start") {
        const options = readOptions();
        if (!options) return;
        payload = { options };
      }
    } catch {
      notice("请填写 1–1440 的整数分钟数；分类 ID 须为不重复的正整数，以英文逗号分隔（最多 100 个）。", true);
      return;
    }
    if (!confirmAction(action, payload)) return;
    commandBusy = true;
    updateControls();
    clearTimeout(pollTimer);
    try {
      // Finish an existing local snapshot before issuing a control mutation.
      if (pollPromise) await pollPromise;
      clearTimeout(pollTimer);
      await fetchJSON("api/control", {
        method: "POST", headers: { "Content-Type": "application/json", "X-Reader-Token": token },
        body: JSON.stringify({ action, payload }),
      });
      notice("操作已由本地服务处理；请以最新状态与证据为准。");
      pollStopped = false;
      await pollStatus();
    } catch (error) {
      if (error.httpStatus === 403) {
        token = null;
        connected = false;
        pollStopped = true;
        badge("connection-state", "需要重新连接", "caution");
      }
      notice(`${reasonText(error.code)}。未自动重试操作；可刷新本地状态后再决定。`, true);
    } finally {
      commandBusy = false;
      updateControls();
      if (!pollStopped && !pageClosed && !pollPromise) {
        clearTimeout(pollTimer);
        pollTimer = setTimeout(pollStatus, POLL_DELAY);
      }
    }
  }

  function pollStatus() {
    if (pollPromise) return pollPromise;
    if (pollStopped || pageClosed) return Promise.resolve();
    clearTimeout(pollTimer);
    pollPromise = (async () => {
      try {
        const next = await fetchJSON("api/status");
        const recovered = pollFailures > 0;
        status = next;
        connected = true;
        pollFailures = 0;
        render();
        if (recovered) notice("本地连接已恢复。没有自动重试控制操作或继续阅读。");
      } catch {
        connected = false;
        pollFailures += 1;
        pollStopped = pollFailures >= MAX_POLL_FAILURES;
        badge("connection-state", "本地服务未连接", "caution");
        notice(pollStopped ? "连续 3 次读取失败，已停止状态轮询。显示的是最后一次本地快照；请手动刷新。" : "本地状态读取失败，将延后重试。当前显示可能已过期，未发起站点操作。", true);
      } finally {
        pollPromise = null;
        updateControls();
        // Reschedule only after completion: status requests never overlap.
        if (!pollStopped && !pageClosed && !commandBusy) {
          pollTimer = setTimeout(pollStatus, Math.min(30000, POLL_DELAY * 2 ** pollFailures));
        }
      }
    })();
    updateControls();
    return pollPromise;
  }

  async function bootstrap() {
    if (bootstrapBusy || commandBusy || pageClosed) return;
    bootstrapBusy = true;
    clearTimeout(pollTimer);
    updateControls();
    try {
      if (pollPromise) await pollPromise;
      clearTimeout(pollTimer);
      const data = await fetchJSON("api/bootstrap");
      if (typeof data.token !== "string" || !data.token) throw new Error("missing_local_token");
      token = data.token;
      pollStopped = false;
      pollFailures = 0;
      notice("本地服务已连接。页面只读取本地状态，不会自动启动浏览器或阅读。");
      await pollStatus();
    } catch {
      token = null;
      connected = false;
      pollStopped = true;
      badge("connection-state", "本地服务未连接", "caution");
      notice("无法初始化本地连接，未执行任何控制操作。请确认服务仍在运行，再刷新本地状态。", true);
    } finally {
      bootstrapBusy = false;
      updateControls();
    }
  }

  // Explicit user controls are the only path to POST requests.
  document.querySelectorAll("[data-action]").forEach((button) => {
    button.addEventListener("click", () => { if (!button.disabled) void sendAction(button.dataset.action); });
  });
  $("run-options").addEventListener("submit", (event) => event.preventDefault());
  $("retry-local").addEventListener("click", () => void bootstrap());
  window.addEventListener("pagehide", () => { pageClosed = true; clearTimeout(pollTimer); });
  window.addEventListener("pageshow", (event) => { if (event.persisted) { pageClosed = false; void bootstrap(); } });
  if (location.pathname.startsWith("/reader")) {
    const checkinLink = $("checkin-link");
    if (checkinLink) checkinLink.hidden = false;
  }
  void bootstrap();
})();
