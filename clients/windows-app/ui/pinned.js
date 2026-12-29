(function(){
  "use strict";
  const T = globalThis.__TAURI__;
  if (!T || !globalThis.StarDiveSurface) return;
  const invoke = T.core.invoke;
  const listen = T.event.listen;
  const stack = document.getElementById("pinnedStack");
  if (!stack) return;

  let prefKey = "prefs";
  globalThis.__STARDIVE_PREF_KEY__ = prefKey;
  function currentLangPref(){
    try {
      const raw = localStorage.getItem(prefKey) || localStorage.getItem("prefs") || localStorage.getItem("prefs-oss") || "{}";
      return JSON.parse(raw)?.uiLanguage || "system";
    } catch {
      return "system";
    }
  }
  let pinnedLang;
  function applyPinnedLang(){
    const pref = currentLangPref();
    const lang = globalThis.StarDiveI18n?.resolveLang?.(pref) ?? "zh-Hans";
    // Other windows save all preferences together. Preserve an in-progress press.
    if (lang === pinnedLang) return;
    pinnedLang = lang;
    globalThis.StarDiveI18n?.applyDocument?.(document, pref);
    document.title = lang === "en" ? "StarDive Widget" : "StarDive 挂件";
    if (store.pinned.length) render();
  }

  const timerUpdates = [];
  let layoutFrame = null;
  const store = globalThis.StarDiveSurface.createStore({
    onAction(payload){
      Promise.resolve(invoke("ui_action", {
        surfaceId: payload.surface_id,
        action: payload.action,
        epoch: payload.epoch ?? null,
        context: payload.context ?? null,
      })).catch(() => {});
    },
    onInsert(text){
      Promise.resolve(invoke("answer_insert", { text })).catch(() => {});
    },
    onTick(){
      for (const update of timerUpdates) update();
    },
    onChange(){
      render();
    },
  });

  function render(){
    if (layoutFrame !== null) cancelAnimationFrame(layoutFrame);
    layoutFrame = null;
    timerUpdates.length = 0;
    stack.replaceChildren();
    if (!store.pinned.length){
      Promise.resolve(invoke("pinned_layout", { visible: false, height: 84 })).catch(() => {});
      return;
    }
    for (const entry of store.pinned){
      stack.appendChild(globalThis.StarDiveSurface.renderEntryDom(document, entry, store, { compact: true, timerUpdates, lang: pinnedLang }));
    }
    layoutFrame = requestAnimationFrame(() => {
      layoutFrame = null;
      const h = Math.max(72, Math.min(420, Math.ceil(stack.getBoundingClientRect().height) + 16));
      Promise.resolve(invoke("pinned_layout", { visible: true, height: h })).catch(() => {});
    });
  }

  applyPinnedLang();
  Promise.resolve(invoke("official_build")).then(isOff => {
    prefKey = isOff === false ? "prefs-oss" : "prefs";
    globalThis.__STARDIVE_PREF_KEY__ = prefKey;
    applyPinnedLang();
  }).catch(() => {});
  addEventListener("storage", e => {
    if (e.key === prefKey) applyPinnedLang();
  });
  listen("ui_surface", ({ payload }) => store.apply(payload));
  listen("ui_surface_close", ({ payload }) => store.close(payload));
  listen("ui_surface_escape", () => store.handleEscapeStop());
})();
