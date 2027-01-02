"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const invoke = (name, args) => window.__TAURI__?.core?.invoke(name, args);
  const listen = (name, fn) => window.__TAURI__?.event?.listen(name, fn);

  let currentStage = "offer";
  let lastSeq = 0;
  let hasRendered = false;

  function isLocked(stage = currentStage) {
    return stage === "applying" || stage === "installing";
  }

  function sendAction(action) {
    if (action === "later" && isLocked()) return;
    Promise.resolve(invoke("update_prompt_action", { action })).catch(() => {});
  }

  function applyState(state) {
    if (!state || typeof state !== "object") return;
    const seq = Number(state.seq) || 0;
    if (seq > 0 && seq <= lastSeq) return;
    if (seq > 0) lastSeq = seq;

    const prevStage = currentStage;
    const stage = String(state.stage || "offer");
    currentStage = stage;
    const lang = state.lang === "en" ? "en" : "zh-Hans";
    const version = String(state.version || "");
    const current = String(state.current || "—");
    const size = Number(state.size) || 0;
    const mb = size ? (size / 1048576).toFixed(1) : "";
    const kind = state.kind === "brain_patch" ? "brain_patch" : "installer";
    const official = state.official !== false;

    document.title = globalThis.StarDiveI18n?.t?.("StarDive 更新", "StarDive Update", lang) || "StarDive 更新";
    $("upHeading").textContent = version ? ("发现新版本 StarDive " + version) : "发现新版本";
    $("upVersionLine").textContent = version
      ? ("当前版本 v" + current + " → 新版本 v" + version + (mb ? " · 约 " + mb + " MB" : ""))
      : "";
    $("upDesc").textContent = kind === "brain_patch"
      ? "仅更新本机核心服务，无需重装应用，几秒即可生效。"
      : (official
        ? "支持断点续传下载，安装前会验证数字签名与 SHA-256。"
        : "官方安装包需要登录锐识账号；如需继续使用自备密钥或本机模型，请更新源码后重新构建。");
    $("upNotes").hidden = !state.hasNotes;

    const progress = state.progress && typeof state.progress === "object" ? state.progress : null;
    if (stage === "offer") {
      $("upProgressWrap").hidden = true;
      $("upAction").textContent = "立即更新";
      $("upAction").disabled = false;
      $("upLater").textContent = "稍后";
      $("upLater").hidden = false;
      $("upLater").disabled = false;
    } else if (stage === "applying") {
      $("upProgressWrap").hidden = true;
      $("upAction").textContent = "立即更新";
      $("upAction").disabled = true;
      $("upLater").textContent = "稍后";
      $("upLater").hidden = false;
      $("upLater").disabled = true;
    } else if (stage === "downloading") {
      const pct = Math.max(0, Math.min(100, Number(progress?.percent) || 0));
      $("upProgressWrap").hidden = false;
      $("upProgress").value = pct;
      $("upProgressText").textContent = String(progress?.text || (pct + "%"));
      $("upAction").textContent = "立即更新";
      $("upAction").disabled = true;
      $("upLater").textContent = "后台下载";
      $("upLater").hidden = false;
      $("upLater").disabled = false;
    } else if (stage === "ready") {
      $("upProgressWrap").hidden = false;
      $("upProgress").value = 100;
      $("upProgressText").textContent = String(progress?.text || "100%");
      $("upAction").textContent = "退出并安装";
      $("upAction").disabled = false;
      $("upLater").textContent = "稍后";
      $("upLater").hidden = false;
      $("upLater").disabled = false;
    } else if (stage === "installing") {
      $("upProgressWrap").hidden = false;
      $("upProgress").value = 100;
      $("upProgressText").textContent = "100%";
      $("upAction").textContent = "退出并安装";
      $("upAction").disabled = true;
      $("upLater").textContent = "稍后";
      $("upLater").hidden = false;
      $("upLater").disabled = true;
    } else if (stage === "done") {
      $("upProgressWrap").hidden = true;
      $("upAction").textContent = "完成";
      $("upAction").disabled = false;
      $("upLater").hidden = true;
      $("upLater").disabled = false;
    }

    const statusText = String(state.statusText || "");
    $("upStatus").textContent = statusText;
    $("upStatus").hidden = !statusText;

    globalThis.StarDiveI18n?.applyDocument?.(document, lang);

    const stageChanged = !hasRendered || stage !== prevStage;
    hasRendered = true;
    if (stageChanged) {
      if (stage === "offer" || stage === "ready") $("upLater")?.focus();
      else if (stage === "done") $("upAction")?.focus();
    }
  }

  $("upNotes").onclick = () => sendAction("notes");
  $("upLater").onclick = () => sendAction("later");
  $("upAction").onclick = () => {
    if ($("upAction").disabled) return;
    sendAction("primary");
  };
  document.addEventListener("keydown", e => {
    if (e.key !== "Escape") return;
    e.preventDefault();
    e.stopPropagation();
    if (!isLocked()) sendAction("later");
  });

  Promise.resolve(listen("update-prompt-sync", ({ payload }) => applyState(payload))).catch(() => {});
  Promise.resolve(invoke("update_prompt_state")).then(state => {
    if (state) applyState(state);
  }).catch(() => {});
})();
