/* StarDive Declarative Micro-Surface Engine (A2UI v1 Subset — 10 Whitelisted Primitives)
 * Strictly CSP-safe: zero innerHTML, zero eval, zero remote resources.
 * Shared by Windows island.html (ephemeral cards) and pinned.html (top-right pinned widgets),
 * and directly testable in Node.js via module.exports.
 */
(function(root, factory){
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.StarDiveSurface = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function(){
  "use strict";

  const MAX_COMPONENTS = 32;
  const MAX_DEPTH = 8;
  const MAX_PINNED = 3;
  const CATALOG = new Set([
    "Column", "Row", "Text", "Badge", "Countdown",
    "Stopwatch", "Checklist", "KeyValue", "ChoiceList", "Button",
  ]);
  const LOCAL_OPS = new Set(["toggle_pause", "reset", "dismiss"]);
  const FORBIDDEN_KEYS = new Set(["__proto__", "prototype", "constructor"]);
  const ALLOWED_GAPS = new Set(["xs", "sm", "md", "lg"]);
  const ALLOWED_JUSTIFY = new Set(["start", "center", "end", "between"]);
  const ALLOWED_TEXT_STYLES = new Set(["title", "subtitle", "body", "caption", "mono"]);
  const ALLOWED_BADGE_TONES = new Set(["neutral", "info", "success", "warning", "danger"]);
  const ALLOWED_BTN_TONES = new Set(["primary", "secondary", "danger", "ghost"]);

  function isSafeKey(k){
    return typeof k === "string" && k.length > 0 && !FORBIDDEN_KEYS.has(k) && !(k in Object.prototype);
  }
  function isPlainObject(v){
    return Boolean(v && typeof v === "object" && !Array.isArray(v));
  }
  function isTextValue(v){
    return typeof v === "string" || (isPlainObject(v) && typeof v["@path"] === "string" && v["@path"].startsWith("/"));
  }
  function ownGet(obj, key){
    return obj && Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : undefined;
  }

  function resolvePointer(path, data){
    if (typeof path !== "string" || !path.startsWith("/") || !data || typeof data !== "object") return undefined;
    const parts = path.slice(1).split("/").map(s => s.replace(/~1/g, "/").replace(/~0/g, "~"));
    let cur = data;
    for (const part of parts){
      if (!part || FORBIDDEN_KEYS.has(part)) return undefined;
      if (!cur || typeof cur !== "object" || !Object.prototype.hasOwnProperty.call(cur, part)) return undefined;
      cur = cur[part];
    }
    return cur;
  }

  function mergeData(base, patch){
    if (!patch || typeof patch !== "object" || Array.isArray(patch)) return base;
    const out = Object.create(null);
    if (base && typeof base === "object" && !Array.isArray(base)){
      for (const [k, v] of Object.entries(base)){
        if (FORBIDDEN_KEYS.has(k)) continue;
        out[k] = v;
      }
    }
    for (const [k, v] of Object.entries(patch)){
      if (FORBIDDEN_KEYS.has(k)) continue;
      if (v && typeof v === "object" && !Array.isArray(v)){
        const prev = Object.prototype.hasOwnProperty.call(out, k) ? out[k] : null;
        out[k] = mergeData(prev && typeof prev === "object" && !Array.isArray(prev) ? prev : Object.create(null), v);
      } else {
        out[k] = v;
      }
    }
    return out;
  }

  function resolveText(val, data){
    if (typeof val === "string") return val;
    if (val && typeof val === "object" && typeof val["@path"] === "string"){
      const r = resolvePointer(val["@path"], data);
      return r === undefined || r === null ? "" : String(r);
    }
    return "";
  }

  function resolveContext(ctx, data){
    if (!ctx || typeof ctx !== "object" || Array.isArray(ctx)) return undefined;
    const out = {};
    for (const [k, v] of Object.entries(ctx)){
      if (FORBIDDEN_KEYS.has(k)) continue;
      if (v && typeof v === "object" && Object.keys(v).length === 1 && typeof v["@path"] === "string"){
        const r = resolvePointer(v["@path"], data);
        if (r !== undefined) out[k] = r;
      } else {
        out[k] = v;
      }
    }
    return Object.keys(out).length ? out : undefined;
  }

  function storedTranslation(zh, en){
    try {
      const key = globalThis.__STARDIVE_PREF_KEY__;
      const raw = (key ? globalThis.localStorage?.getItem(key) : null)
        || globalThis.localStorage?.getItem("prefs")
        || globalThis.localStorage?.getItem("prefs-oss")
        || "{}";
      const pref = JSON.parse(raw)?.uiLanguage || "system";
      if (globalThis.StarDiveI18n?.t) return globalThis.StarDiveI18n.t(zh, en, pref);
    } catch {}
    return zh;
  }

  function formatClock(totalSeconds){
    const s = Math.max(0, Math.floor(totalSeconds));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    const pad = n => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(sec)}` : `${pad(m)}:${pad(sec)}`;
  }

  function parseSurface(wire){
    if (!wire || typeof wire !== "object") return null;
    if (typeof wire.surface_id !== "string" || !wire.surface_id || wire.op !== "upsert") return null;
    const comps = wire.components;
    if (!Array.isArray(comps) || comps.length < 1 || comps.length > MAX_COMPONENTS) return null;

    const nodes = Object.create(null);
    let firstId = "";
    for (const raw of comps){
      if (!isPlainObject(raw)) return null;
      const id = raw.id, type = raw.type;
      if (!isSafeKey(id) || typeof type !== "string" || !CATALOG.has(type)) return null;
      if (ownGet(nodes, id)) return null;
      if (!firstId) firstId = id;

      if ((type === "Column" || type === "Row") && (!Array.isArray(raw.children) || !raw.children.length)) return null;
      if (type === "Countdown"){
        const hasDur = typeof raw.duration_ms === "number" && Number.isFinite(raw.duration_ms) && raw.duration_ms >= 1000 && raw.duration_ms <= 86400000;
        const hasEnd = typeof raw.end_ts === "number" && Number.isFinite(raw.end_ts) && raw.end_ts > 0;
        if (!hasDur && !hasEnd) return null;
        if (raw.on_finish !== undefined && (!isPlainObject(raw.on_finish) || typeof raw.on_finish.name !== "string" || !raw.on_finish.name.trim())) return null;
      }
      if (type === "Checklist"){
        if (!Array.isArray(raw.items) || !raw.items.length || raw.items.length > 12) return null;
        for (const it of raw.items){
          if (!isPlainObject(it) || typeof it.text !== "string") return null;
          if (it.id !== undefined && !isSafeKey(it.id)) return null;
        }
      }
      if (type === "KeyValue"){
        if (!Array.isArray(raw.items) || !raw.items.length || raw.items.length > 12) return null;
        for (const it of raw.items){
          if (!isPlainObject(it) || typeof it.label !== "string" || !isTextValue(it.value)) return null;
        }
      }
      if (type === "ChoiceList"){
        if (!Array.isArray(raw.items) || !raw.items.length || raw.items.length > 8 || typeof raw.action !== "string" || !raw.action) return null;
        for (const it of raw.items){
          if (!isPlainObject(it) || typeof it.title !== "string") return null;
        }
      }
      if (type === "Button"){
        if (typeof raw.label !== "string" || !raw.label) return null;
        const hasLocal = Boolean(isPlainObject(raw.local_op) && LOCAL_OPS.has(raw.local_op.op));
        const hasAction = Boolean(isPlainObject(raw.action) && typeof raw.action.name === "string" && raw.action.name);
        if (hasLocal === hasAction) return null;
        if (hasLocal && raw.local_op.op !== "dismiss" && !isSafeKey(raw.local_op.target)) return null;
      }
      nodes[id] = raw;
    }

    const rootId = ownGet(nodes, "root") ? "root" : firstId;
    const visiting = new Set(), visited = new Set();
    function walk(nid, depth){
      if (depth > MAX_DEPTH || !isSafeKey(nid) || visiting.has(nid) || visited.has(nid) || !ownGet(nodes, nid)) return false;
      visiting.add(nid);
      const node = ownGet(nodes, nid);
      if (node.type === "Column" || node.type === "Row"){
        for (const cid of node.children){
          if (typeof cid !== "string" || !walk(cid, depth + 1)) return false;
        }
      }
      visiting.delete(nid);
      visited.add(nid);
      return true;
    }
    if (!walk(rootId, 1)) return null;

    return {
      surfaceId: wire.surface_id,
      placement: wire.placement === "corner_pill" ? "corner_pill" : "island",
      lifecycle: wire.lifecycle === "pinned" ? "pinned" : "ephemeral",
      epoch: typeof wire.epoch === "number" && Number.isFinite(wire.epoch) ? wire.epoch : undefined,
      ttlMs: typeof wire.ttl_ms === "number" && Number.isFinite(wire.ttl_ms) ? wire.ttl_ms : undefined,
      fallbackText: String(wire.fallback_text || ""),
      rootId,
      nodes,
      data: wire.data && typeof wire.data === "object" && !Array.isArray(wire.data)
        ? mergeData(Object.create(null), wire.data)
        : Object.create(null),
    };
  }

  function defaultChime(){
    try {
      const AudioCtx = globalThis.AudioContext || globalThis.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(880, ctx.currentTime);
      gain.gain.setValueAtTime(0.08, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.35);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.36);
      setTimeout(() => ctx.close?.().catch?.(() => {}), 500);
    } catch {}
  }

  function createStore(opts){
    const nowFn = (opts && opts.now) || (() => Date.now() / 1000);
    const chimeFn = (opts && opts.playChime) || defaultChime;
    const onAction = (opts && opts.onAction) || (() => {});
    const onInsert = (opts && opts.onInsert) || (() => {});
    const onCopy = (opts && opts.onCopy) || (text => {
      try { globalThis.navigator?.clipboard?.writeText?.(text).catch?.(() => {}); } catch {}
    });
    const onChange = (opts && opts.onChange) || (() => {});
    const onTick = opts?.onTick || onChange;

    let ephemeral = null;
    let pinned = [];
    let tickHandle = null;
    const ttlTimers = new Map();

    function allEntries(){
      return (ephemeral ? [ephemeral] : []).concat(pinned);
    }

    function findEntry(surfaceId){
      if (ephemeral && ephemeral.surface.surfaceId === surfaceId) return ephemeral;
      return pinned.find(e => e.surface.surfaceId === surfaceId) || null;
    }

    function clearTtl(surfaceId){
      const t = ttlTimers.get(surfaceId);
      if (t){ clearTimeout(t); ttlTimers.delete(surfaceId); }
    }

    function hasActiveTimer(){
      for (const entry of allEntries()){
        for (const cd of Object.values(entry.countdowns)){
          if (!cd.isPaused && !cd.isFinished) return true;
        }
        for (const sw of Object.values(entry.stopwatches)){
          if (!sw.isPaused) return true;
        }
      }
      return false;
    }

    function syncTickTimer(){
      if (hasActiveTimer()){
        if (!tickHandle && typeof setInterval === "function"){
          tickHandle = setInterval(() => tickNow(), 100);
        }
      } else if (tickHandle){
        clearInterval(tickHandle);
        tickHandle = null;
      }
    }

    function initEntry(parsed){
      const now = nowFn();
      const countdowns = Object.create(null);
      const stopwatches = Object.create(null);
      const checklistChecked = Object.create(null);
      for (const [cid, node] of Object.entries(parsed.nodes)){
        if (node.type === "Countdown"){
          let rem = 10;
          if (typeof node.duration_ms === "number" && Number.isFinite(node.duration_ms) && node.duration_ms >= 1000 && node.duration_ms <= 86400000){
            rem = node.duration_ms / 1000;
          } else if (typeof node.end_ts === "number" && Number.isFinite(node.end_ts) && node.end_ts > 0){
            rem = Math.max(0, node.end_ts - Date.now() / 1000);
          }
          const finished = rem <= 0;
          countdowns[cid] = {
            total: Math.max(1, rem),
            remaining: rem,
            isPaused: false,
            isFinished: finished,
            finishInvalidated: false,
            deadline: finished ? null : now + rem,
          };
        } else if (node.type === "Stopwatch"){
          const auto = node.autostart !== false;
          stopwatches[cid] = {
            elapsed: 0,
            isPaused: !auto,
            startedAt: auto ? now : null,
          };
        } else if (node.type === "Checklist"){
          const map = Object.create(null);
          for (let i = 0; i < node.items.length; i++){
            const item = node.items[i];
            map[item.id || `item_${i + 1}`] = Boolean(item.checked);
          }
          checklistChecked[cid] = map;
        }
      }
      return { surface: parsed, countdowns, stopwatches, checklistChecked };
    }

    function apply(wire){
      if (!wire || typeof wire !== "object") return false;
      if (wire.op === "patch_data"){
        const entry = findEntry(wire.surface_id);
        if (!entry) return false;
        entry.surface.data = mergeData(entry.surface.data, wire.data);
        onChange();
        return true;
      }
      const parsed = parseSurface(wire);
      if (!parsed) return false;
      const entry = initEntry(parsed);
      if (parsed.lifecycle === "pinned"){
        const idx = pinned.findIndex(e => e.surface.surfaceId === parsed.surfaceId);
        if (idx >= 0){
          clearTtl(parsed.surfaceId);
          pinned[idx] = entry;
        } else {
          while (pinned.length >= MAX_PINNED){
            const evicted = pinned.shift();
            clearTtl(evicted.surface.surfaceId);
          }
          pinned.push(entry);
        }
      } else {
        if (ephemeral) clearTtl(ephemeral.surface.surfaceId);
        ephemeral = entry;
      }
      if (parsed.ttlMs && parsed.ttlMs > 0 && typeof setTimeout === "function"){
        clearTtl(parsed.surfaceId);
        ttlTimers.set(parsed.surfaceId, setTimeout(() => dismiss(parsed.surfaceId), parsed.ttlMs));
      }
      syncTickTimer();
      onChange();
      return true;
    }

    function dismiss(surfaceId){
      clearTtl(surfaceId);
      let changed = false;
      if (ephemeral && ephemeral.surface.surfaceId === surfaceId){
        ephemeral = null;
        changed = true;
      }
      const nextPinned = pinned.filter(e => e.surface.surfaceId !== surfaceId);
      if (nextPinned.length !== pinned.length){
        pinned = nextPinned;
        changed = true;
      }
      syncTickTimer();
      if (changed) onChange();
    }

    function close(wire){
      if (!wire || typeof wire.surface_id !== "string") return;
      if (wire.surface_id === "*"){
        if (ephemeral){ clearTtl(ephemeral.surface.surfaceId); ephemeral = null; }
        if (wire.include_pinned === true){
          for (const e of pinned) clearTtl(e.surface.surfaceId);
          pinned = [];
        }
        syncTickTimer();
        onChange();
        return;
      }
      dismiss(wire.surface_id);
    }

    function handleEscapeStop(){
      if (ephemeral){
        clearTtl(ephemeral.surface.surfaceId);
        ephemeral = null;
      }
      for (const entry of pinned){
        for (const cd of Object.values(entry.countdowns)){
          cd.finishInvalidated = true;
        }
      }
      syncTickTimer();
      onChange();
    }

    function performLocalOp(surfaceId, localOp, renderedEntry){
      if (!localOp) return;
      const entry = findEntry(surfaceId);
      // A clock tick keeps this entry. An upsert replaces it, even with the same ID.
      if (renderedEntry && entry !== renderedEntry) return;
      if (localOp.op === "dismiss"){ dismiss(surfaceId); return; }
      if (!entry) return;
      const now = nowFn();
      const cd = entry.countdowns[localOp.target];
      const sw = entry.stopwatches[localOp.target];
      if (localOp.op === "toggle_pause"){
        if (cd){
          if (cd.isFinished){
            cd.remaining = cd.total;
            cd.isPaused = false;
            cd.isFinished = false;
            cd.deadline = now + cd.total;
          } else if (cd.isPaused){
            cd.isPaused = false;
            cd.deadline = now + cd.remaining;
          } else if (cd.deadline !== null && cd.deadline <= now){
            // Use the normal finish path if the pause beat the next tick.
            tickNow();
            return;
          } else {
            cd.remaining = Math.max(0, (cd.deadline ?? now) - now);
            cd.isPaused = true;
            cd.deadline = null;
          }
        }
        if (sw){
          if (sw.isPaused){
            sw.isPaused = false;
            sw.startedAt = now - sw.elapsed;
          } else {
            sw.elapsed = Math.max(0, now - (sw.startedAt || now));
            sw.isPaused = true;
            sw.startedAt = null;
          }
        }
      } else if (localOp.op === "reset"){
        if (cd){
          cd.remaining = cd.total;
          cd.isPaused = false;
          cd.isFinished = false;
          cd.deadline = now + cd.total;
        }
        if (sw){
          sw.elapsed = 0;
          sw.startedAt = sw.isPaused ? null : now;
        }
      }
      syncTickTimer();
      onChange();
    }

    function toggleChecklist(surfaceId, compId, itemId){
      const entry = findEntry(surfaceId);
      if (!entry) return;
      if (!entry.checklistChecked[compId]) entry.checklistChecked[compId] = Object.create(null);
      entry.checklistChecked[compId][itemId] = !entry.checklistChecked[compId][itemId];
      onChange();
    }

    function triggerAction(surfaceId, spec){
      const entry = findEntry(surfaceId);
      if (!entry || !spec || !spec.name) return;
      const payload = {
        surface_id: surfaceId,
        action: spec.name,
        epoch: entry.surface.epoch,
        context: resolveContext(spec.context, entry.surface.data),
      };
      if (entry.surface.lifecycle === "ephemeral") dismiss(surfaceId);
      onAction(payload);
    }

    function selectChoice(surfaceId, actionName, item, index){
      const entry = findEntry(surfaceId);
      if (!entry) return;
      const payload = {
        surface_id: surfaceId,
        action: actionName,
        epoch: entry.surface.epoch,
        context: { id: item.id, index, title: item.title },
      };
      if (entry.surface.lifecycle === "ephemeral") dismiss(surfaceId);
      onAction(payload);
    }

    function tickNow(){
      const now = nowFn();
      let dirty = false;
      const finishedQueue = [];
      for (const entry of allEntries()){
        for (const [cid, cd] of Object.entries(entry.countdowns)){
          if (cd.isPaused || cd.isFinished || cd.deadline === null) continue;
          const next = cd.deadline - now;
          if (next <= 0){
            cd.remaining = 0;
            cd.isFinished = true;
            cd.deadline = null;
            dirty = true;
            const node = entry.surface.nodes[cid];
            const sound = node.sound_on_end !== false;
            let cb = null;
            if (node.on_finish && !cd.finishInvalidated){
              cb = {
                surface_id: entry.surface.surfaceId,
                action: node.on_finish.name,
                epoch: entry.surface.epoch,
                context: resolveContext(node.on_finish.context, entry.surface.data),
              };
            }
            finishedQueue.push({ sound, cb });
          } else {
            cd.remaining = next;
            dirty = true;
          }
        }
        for (const sw of Object.values(entry.stopwatches)){
          if (sw.isPaused || sw.startedAt === null) continue;
          sw.elapsed = Math.max(0, now - sw.startedAt);
          dirty = true;
        }
      }
      for (const item of finishedQueue){
        if (item.sound) chimeFn();
        if (item.cb) onAction(item.cb);
      }
      syncTickTimer();
      if (dirty) onTick();
    }

    function dispose(){
      if (tickHandle){ clearInterval(tickHandle); tickHandle = null; }
      for (const t of ttlTimers.values()) clearTimeout(t);
      ttlTimers.clear();
    }

    return {
      get ephemeral(){ return ephemeral; },
      get pinned(){ return pinned; },
      apply, close, dismiss, handleEscapeStop, performLocalOp,
      toggleChecklist, triggerAction, selectChoice, tickNow, dispose,
      copyValue: onCopy,
      insertValue: onInsert,
    };
  }

  // Each WebView owns one layout request and the clocks in its current DOM.
  // Normal ticks must not replace buttons or ask the native window to resize.
  function createView(doc){
    const updates = [];
    let frame = null, generation = 0, disposed = false;
    function reset(){
      generation++;
      updates.length = 0;
      if (frame != null) cancelAnimationFrame(frame);
      frame = null;
    }
    function layout(measure){
      if (disposed) return;
      const current = generation;
      frame = requestAnimationFrame(() => {
        if (current !== generation) return;
        frame = null;
        measure();
      });
    }
    function tick(){
      if (!doc.hidden) for (const update of updates) update();
    }
    function connect(store, listen, beforeEscape){
      const handlers = [
        ["ui_surface", store.apply],
        ["ui_surface_close", store.close],
        ["ui_surface_escape", () => { beforeEscape?.(); store.handleEscapeStop(); }],
      ].map(([name, fn]) => listen(name, event => {
        if (!disposed) fn(event?.payload);
      }));
      function shutdown(event){
        if (event.persisted) return;
        disposed = true;
        reset();
        store.dispose();
        doc.removeEventListener("visibilitychange", tick);
        globalThis.removeEventListener("pagehide", shutdown);
        for (const handler of handlers) Promise.resolve(handler).then(off => off?.()).catch(() => {});
      }
      doc.addEventListener("visibilitychange", tick);
      globalThis.addEventListener("pagehide", shutdown);
    }
    return { reset, layout, tick, connect, updates };
  }

  function renderEntryDom(doc, entry, store, opts){
    const compact = Boolean(opts && opts.compact);
    // Pinned widgets re-render on language change. Reuse that language across timer ticks.
    const sfTr = opts?.lang ? (zh, en) => globalThis.StarDiveI18n?.t?.(zh, en, opts.lang) ?? zh : storedTranslation;
    const data = entry.surface.data;
    const el = (tag, cls, text) => {
      const n = doc.createElement(tag);
      if (cls) n.className = cls;
      if (text !== undefined) n.textContent = text;
      return n;
    };

    // A running timer must not replace a button between pointerdown and pointerup.
    function bindTimer(update){
      update();
      opts?.timerUpdates?.push(update);
    }

    function setText(node, value){
      if (node.textContent !== value) node.textContent = value;
    }

    function renderNode(id){
      const node = ownGet(entry.surface.nodes, id);
      if (!node) return el("span");

      if (node.type === "Column" || node.type === "Row"){
        const gap = ALLOWED_GAPS.has(node.gap) ? node.gap : "sm";
        const justify = ALLOWED_JUSTIFY.has(node.justify) ? node.justify : "start";
        const cls = node.type === "Column"
          ? `sf-col sf-gap-${gap}`
          : `sf-row sf-gap-${gap} sf-justify-${justify}`;
        const box = el("div", cls);
        for (const cid of node.children) box.appendChild(renderNode(cid));
        return box;
      }

      if (node.type === "Text"){
        const textStyle = ALLOWED_TEXT_STYLES.has(node.style) ? node.style : "body";
        return el("div", `sf-text sf-text-${textStyle}`, resolveText(node.text, data));
      }

      if (node.type === "Badge"){
        const tone = ALLOWED_BADGE_TONES.has(node.tone) ? node.tone : "neutral";
        return el("span", `sf-badge sf-tone-${tone}`, resolveText(node.text, data));
      }

      if (node.type === "Countdown"){
        const cd = ownGet(entry.countdowns, id);
        if (!cd) return el("span");
        const wrap = el("div", "sf-countdown");
        const head = el("div", "sf-countdown-head");
        const clock = el("span", "sf-clock");
        const label = el("span", "sf-label");
        head.appendChild(clock);
        head.appendChild(label);
        const track = el("div", "sf-progress-track");
        const fill = el("div", "sf-progress-fill");
        bindTimer(() => {
          const finished = cd.isFinished;
          const remaining = finished ? 0 : Math.ceil(cd.remaining);
          const ratio = finished ? 1 : Math.max(0, Math.min(1, cd.remaining / cd.total));
          setText(clock, formatClock(remaining));
          setText(label, finished ? sfTr("时间到", "Time's up") : (node.label || sfTr("倒计时", "Countdown")));
          const classes = "sf-countdown" + (finished ? " is-finished" : "") + (cd.isPaused ? " is-paused" : "");
          if (wrap.className !== classes) wrap.className = classes;
          const width = Math.round(ratio * 100) + "%";
          if (fill.style.width !== width) fill.style.width = width;
        });
        track.appendChild(fill);
        wrap.appendChild(head);
        wrap.appendChild(track);
        return wrap;
      }

      if (node.type === "Stopwatch"){
        const sw = ownGet(entry.stopwatches, id);
        if (!sw) return el("span");
        const paused = Boolean(sw.isPaused);
        const wrap = el("div", `sf-stopwatch${paused ? " is-paused" : ""}`);
        const clock = el("span", "sf-clock");
        wrap.appendChild(clock);
        bindTimer(() => setText(clock, formatClock(sw.elapsed)));
        wrap.appendChild(el("span", "sf-label", node.label || sfTr("计时", "Stopwatch")));
        return wrap;
      }

      if (node.type === "Checklist"){
        const checkedMap = ownGet(entry.checklistChecked, id) || Object.create(null);
        const doneCount = node.items.filter((it, idx) => Boolean(ownGet(checkedMap, it.id || `item_${idx + 1}`))).length;
        const wrap = el("div", "sf-checklist");
        const head = el("div", "sf-checklist-head");
        if (node.title) head.appendChild(el("span", "sf-text sf-text-title", node.title));
        head.appendChild(el("span", `sf-badge ${doneCount === node.items.length ? "sf-tone-success" : "sf-tone-neutral"}`, `${doneCount}/${node.items.length}`));
        wrap.appendChild(head);
        for (let i = 0; i < node.items.length; i++){
          const item = node.items[i];
          const itemId = item.id || `item_${i + 1}`;
          const isDone = Boolean(ownGet(checkedMap, itemId));
          const btn = el("button", `sf-check-item${isDone ? " is-done" : ""}`);
          btn.type = "button";
          btn.appendChild(el("span", "sf-check-box", isDone ? "✓" : ""));
          btn.appendChild(el("span", "sf-check-text", item.text));
          btn.onclick = () => store.toggleChecklist(entry.surface.surfaceId, id, itemId);
          wrap.appendChild(btn);
        }
        return wrap;
      }

      if (node.type === "KeyValue"){
        const wrap = el("div", "sf-kv-list");
        for (const item of node.items){
          const val = resolveText(item.value, data);
          const row = el("div", "sf-kv-row");
          const meta = el("div", "sf-kv-meta");
          meta.appendChild(el("span", "sf-kv-label", item.label));
          meta.appendChild(el("span", "sf-kv-value", val));
          const acts = el("div", "sf-kv-actions");
          if (item.copyable !== false){
            const cbtn = el("button", "sf-btn sf-btn-secondary sf-btn-xs", sfTr("复制", "Copy"));
            cbtn.type = "button";
            cbtn.onclick = () => {
              store.copyValue(val);
              cbtn.textContent = sfTr("已复制", "Copied");
              if (typeof setTimeout === "function") setTimeout(() => { cbtn.textContent = sfTr("复制", "Copy"); }, 1200);
            };
            acts.appendChild(cbtn);
          }
          if (item.insertable === true){
            const ibtn = el("button", "sf-btn sf-btn-primary sf-btn-xs", sfTr("填入", "Insert"));
            ibtn.type = "button";
            ibtn.onclick = () => store.insertValue(val);
            acts.appendChild(ibtn);
          }
          row.appendChild(meta);
          row.appendChild(acts);
          wrap.appendChild(row);
        }
        return wrap;
      }

      if (node.type === "ChoiceList"){
        const wrap = el("div", "sf-choice-list");
        node.items.forEach((item, idx) => {
          const btn = el("button", "sf-choice-item");
          btn.type = "button";
          btn.appendChild(el("span", "sf-choice-index", String(idx + 1)));
          const body = el("span", "sf-choice-body");
          body.appendChild(el("span", "sf-choice-title", item.title));
          if (item.subtitle) body.appendChild(el("span", "sf-choice-sub", item.subtitle));
          btn.appendChild(body);
          if (item.badge) btn.appendChild(el("span", "sf-badge sf-tone-info", item.badge));
          btn.onclick = () => store.selectChoice(entry.surface.surfaceId, node.action, item, idx + 1);
          wrap.appendChild(btn);
        });
        return wrap;
      }

      if (node.type === "Button"){
        const label = compact && node.local_op?.op === "dismiss" ? "×" : node.label;
        const btnTone = ALLOWED_BTN_TONES.has(node.tone) ? node.tone : "secondary";
        const btn = el("button", `sf-btn sf-btn-${btnTone}${compact ? " sf-btn-compact" : ""}`, label);
        btn.type = "button";
        btn.title = node.label;
        if (node.local_op?.op === "toggle_pause"){
          const target = node.local_op.target;
          const timer = ownGet(entry.countdowns, target) || ownGet(entry.stopwatches, target);
          if (timer) bindTimer(() => {
            setText(btn, timer.isFinished ? sfTr("重来", "Restart") : (timer.isPaused ? sfTr("继续", "Resume") : label));
          });
        }
        btn.onclick = () => {
          if (node.local_op) store.performLocalOp(entry.surface.surfaceId, node.local_op, entry);
          else if (node.action) store.triggerAction(entry.surface.surfaceId, node.action);
        };
        return btn;
      }

      return el("span");
    }

    const cardClass = compact ? "sf-card sf-card-pinned" : "sf-card sf-card-island";
    const card = el("div", cardClass);
    const timers = Object.values(entry.countdowns);
    if (timers.length) bindTimer(() => {
      const classes = cardClass + (timers.some(cd => cd.isFinished) ? " is-finished" : "");
      if (card.className !== classes) card.className = classes;
    });
    if (compact) card.setAttribute("data-tauri-drag-region", "");
    card.appendChild(renderNode(entry.surface.rootId));
    return card;
  }

  return {
    CATALOG,
    parseSurface,
    resolvePointer,
    mergeData,
    formatClock,
    createStore,
    createView,
    renderEntryDom,
  };
});
