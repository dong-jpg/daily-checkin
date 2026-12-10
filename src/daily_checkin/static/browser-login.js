"use strict";

(() => {
  const state = document.getElementById("helper-state");
  const message = document.getElementById("helper-message");
  const error = document.getElementById("helper-error");

  function show(messageText, kind) {
    message.textContent = messageText;
    state.textContent = kind || "等待中";
  }

  function fail(text) {
    error.textContent = text;
    error.hidden = false;
    state.textContent = "失败";
  }

  const ticket = window.location.hash.slice(1);
  if (!/^[A-Za-z0-9_-]{40,100}$/.test(ticket)) {
    fail("登录票据无效，请从工具界面重新发起登录。");
    return;
  }

  let finished = false;

  async function poll() {
    try {
      const response = await fetch("/api/browser-relay/state", {
        headers: {"X-Browser-Relay-Ticket": ticket},
        credentials: "same-origin", cache: "no-store",
      });
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      show(data.message, data.status);
      if (data.status === "done" || data.status === "error" || data.status === "cancelled") {
        finished = true;
        return;
      }
    } catch {
      fail("无法连接本机服务，请确认工具仍在运行。");
      finished = true;
      return;
    }
    setTimeout(poll, 1500);
  }

  poll();
})();
