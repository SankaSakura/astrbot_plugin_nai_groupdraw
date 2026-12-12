(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const write = (id, value) => { byId(id).textContent = value; };
  const valid = n => Number.isFinite(n) && n >= 0;
  const count = (n, unit = "") => valid(n) ? n.toLocaleString("zh-CN") + unit : "—";
  const pad = n => String(n).padStart(2, "0");
  const period = 30000;
  let timer, lastAttempt = 0, busy = false;

  function size(bytes) {
    if (!valid(bytes)) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let i = 0;
    while (bytes >= 1024 && i < units.length - 1) {
      bytes /= 1024;
      i++;
    }
    return bytes.toFixed(i === 0 ? 0 : 1) + " " + units[i];
  }

  function duration(seconds) {
    if (!valid(seconds)) return "—";
    const days = Math.floor(seconds / 86400);
    const clock = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60];
    return (days ? days + " 天 " : "") + clock.map(pad).join(":");
  }

  function resource(id, data) {
    const container = id === "container";
    const unlimited = container && data.unlimited === true;
    const total = container ? data.limit_bytes : data.total_bytes;
    const used = data.used_bytes;
    const showRatio = valid(used) && valid(total) && total > 0 && !unlimited;
    const percent = showRatio ? used / total * 100 : 0;
    write(id + "-pct", showRatio ? percent.toFixed(1) + "%" : "—");
    const bar = byId(id + "-bar");
    bar.style.width = Math.min(percent, 100) + "%";
    bar.classList.toggle("high", percent >= 90);

    if (container) {
      const version = [1, 2].includes(data.version) ? "cgroup v" + data.version + " · " : "";
      write(id + "-used", valid(used) ? "已用 " + size(used) : "未读取到容器用量");
      const limit = valid(total) ? "本级上限 " + size(total) : "本级上限未知";
      write(id + "-detail", version + (unlimited ? "本级未设上限" : limit));
    } else {
      write(id + "-used", "已用 " + size(used) + " / " + size(total));
      write(id + "-detail", "可用 " + size(id === "disk" ? data.free_bytes : data.available_bytes));
    }
  }

  function render(data) {
    const { queues = {}, activity = {}, references = {}, cleanup = {}, services = {} } = data;
    write("uptime", duration(data.uptime_seconds));
    const queue = queues.NAI, calls = activity.NAI;
    write("NAI-state", queue.active === true ? "处理中" : queue.active === false ? "空闲" : "—");
    byId("NAI-state").classList.toggle("busy", queue.active === true);
    write("NAI-queue", count(queue.waiting) + " / " + count(queue.capacity));
    write("waiting", count(queue.waiting));
    write("success", count(calls.success));
    write("failed", count(calls.failed));
    for (const key of ["memory", "container", "disk"]) resource(key, data[key] || {});
    for (const key of ["nai", "deepseek"]) {
      const state = services[key];
      write(key, typeof state === "string" && state ? state : "未知");
      byId(key).classList.toggle("warning", state === "未配置密钥");
    }

    write("cache-total", size(references.total_bytes));
    for (const part of ["active", "expired"]) {
      const groups = references[part + "_groups"], bytes = references[part + "_bytes"];
      write("cache-" + part, valid(groups) ? count(groups, " 组") + " · " + size(bytes) : "—");
    }
    // The pending total includes active timers, which in turn include expired timers.
    const { pending, active, due } = cleanup;
    const difference = (total, subset) => valid(total) && valid(subset) ? count(total - subset, " 项") : "—";
    write("pending", count(pending, " 项"));
    write("not-started", difference(pending, active));
    write("countdown", difference(active, due));
    write("due", count(due, " 项"));
    byId("due").classList.toggle("warning", due > 0);
  }

  function notice(state, message) {
    const denied = state === "denied";
    byId("metrics").hidden = true;
    byId("notice").hidden = false;
    byId("notice").dataset.state = state;
    write("notice-title", denied ? "当前账号没有查看权限" : "未能读取运行状态");
    write("notice-message", typeof message === "string" ? message : "");
    byId("permission").hidden = !denied;
    byId("fallback").hidden = false;
    write("updated", denied ? "需要管理员权限" : "读取失败 · 30 秒后重试");
  }

  async function request(bridge, deadline) {
    await bridge.ready();
    if (document.hidden || Date.now() >= deadline) return;
    const result = await bridge.apiGet("status");
    return result?.data?.state ? result.data : result;
  }

  function schedule() {
    clearTimeout(timer);
    if (document.hidden || busy) return;
    timer = setTimeout(refresh, Math.max(0, lastAttempt + period - Date.now()));
  }

  async function refresh() {
    if (document.hidden || busy) return;
    clearTimeout(timer);
    busy = true;
    byId("refresh").disabled = true;
    write("updated", "正在刷新…");
    let timeout;
    try {
      const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
      if (!bridge) {
        notice("error", "请从 AstrBot WebUI 打开此面板，或升级到支持插件面板的版本。");
        return;
      }
      const timeoutMs = 15000;
      const expired = new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error("timeout")), timeoutMs);
      });
      const result = await Promise.race([request(bridge, Date.now() + timeoutMs), expired]);
      if (document.hidden) return;
      if (result?.state === "denied" || result?.state === "error") {
        notice(result.state, result.message);
      } else if (result?.state === "ok" && result.metrics?.queues?.NAI && result.metrics?.activity?.NAI) {
        render(result.metrics);
        byId("notice").hidden = true;
        byId("metrics").hidden = false;
        const now = new Date();
        const time = [now.getHours(), now.getMinutes(), now.getSeconds()].map(pad).join(":");
        write("updated", time + " 更新 · 每 30 秒刷新");
      } else {
        notice("error", "状态数据不完整，请刷新重试。");
      }
    } catch {
      notice("error", "请检查 AstrBot 登录状态和网络连接后刷新。");
    } finally {
      clearTimeout(timeout);
      busy = false;
      byId("refresh").disabled = false;
      lastAttempt = document.hidden ? 0 : Date.now();
      schedule();
    }
  }

  byId("refresh").addEventListener("click", refresh);
  document.addEventListener("visibilitychange", schedule);
  schedule();
})();
