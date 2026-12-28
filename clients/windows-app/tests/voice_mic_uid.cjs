// Pure Node VM unit test for per-microphone WASAPI UID voiceprint isolation in app.js.
// Covers Mac #700 SpeakerProfileController parity + Windows WASAPI-only mic_uid rule.
const {readFileSync} = require("node:fs");
const crypto = require("node:crypto");
const vm = require("node:vm");
const assert = require("node:assert/strict");

const src = readFileSync(require.resolve("../ui/app.js"), "utf8");

async function sha256Hex(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest("hex");
}

function makeEl(id = "") {
  const listeners = {};
  const el = {
    id,
    value: "",
    textContent: "",
    innerText: "",
    checked: false,
    disabled: false,
    hidden: false,
    inert: false,
    open: false,
    className: "",
    children: [],
    dataset: {},
    style: {},
    selectedOptions: [{text: "系统默认"}],
    firstElementChild: {textContent: ""},
    lastElementChild: {textContent: ""},
    firstChild: {textContent: ""},
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, on) { if (on === undefined) { if (this._set.has(c)) this._set.delete(c); else this._set.add(c); } else if (on) this._set.add(c); else this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    setAttribute(k, v) { this[k] = v; },
    removeAttribute(k) { delete this[k]; },
    addEventListener(k, fn) { (listeners[k] ??= []).push(fn); },
    removeEventListener() {},
    replaceChildren(...nodes) { this.children = nodes; },
    remove() {},
    append(...nodes) { this.children.push(...nodes); },
    appendChild(n) { this.children.push(n); return n; },
    add(opt) { this.children.push(opt); },
    insertAdjacentHTML() {},
    closest() { return {hidden: false, dataset: {}}; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() {},
    scrollIntoView() {},
    setCustomValidity() {},
    reportValidity() {},
    showModal() { this.open = true; },
    close() { this.open = false; },
    click() { this.onclick?.({isTrusted: true}); },
  };
  return el;
}

function createSettingsHarness({nativeDevicesImpl, requestImpl, mediaDevicesImpl}) {
  const ids = {};
  const events = {};
  const storage = {prefs: JSON.stringify({provider: "raixis", speech: "raixis-live", mode: "drive", speaker: "off", target: "pointer", label: "屏幕"})};
  const getElementById = id => (ids[id] ??= makeEl(id));
  // Ensure required nav/section/input containers exist.
  const navButtons = [0, 1, 2, 3].map(i => Object.assign(makeEl("nav" + i), {dataset: {page: String(i)}, textContent: ["通用", "账号与语音", "隐私", "关于"][i]}));
  const sections = Array.from({length: 8}, (_, i) => makeEl("sec" + i));
  const micModeButtons = ["quiet", "auto", "nearfield"].map(m => Object.assign(makeEl("mm-" + m), {dataset: {mode: m}}));
  ids.micMode = Object.assign(makeEl("micMode"), {children: micModeButtons});
  ids.modes = makeEl("modes");
  ids.scopes = makeEl("scopes");
  ids.obScopes = Object.assign(makeEl("obScopes"), {children: [makeEl("obs0"), makeEl("obs1")]});
  ids.uiLanguage = Object.assign(makeEl("uiLanguage"), {children: []});
  ids.connectionMode = Object.assign(makeEl("connectionMode"), {children: []});
  ids.providers = Object.assign(makeEl("providers"), {children: []});
  ids.micDevice = makeEl("micDevice");
  Object.defineProperty(ids.micDevice, "selectedOptions", {
    get() {
      const opt = this.children.find(o => o.value === this.value);
      return opt ? [opt] : [{text: "系统默认", value: ""}];
    },
  });
  ids.speech = Object.assign(makeEl("speech"), {selectedOptions: [{text: "云端"}]});
  ids.target = Object.assign(makeEl("target"), {selectedOptions: [{text: "屏幕"}]});
  ids.obTarget = Object.assign(makeEl("obTarget"), {selectedOptions: [{text: "屏幕"}]});

  const tauri = {
    core: {
      invoke(name, args = {}) {
        if (name === "official_build") return {then(fn) { fn(true); }};
        if (name === "native_mic_devices") return nativeDevicesImpl(args);
        if (name === "request") return requestImpl(args.req);
        if (name === "island_activity") return Promise.resolve(false);
        if (name === "journal_enabled") return Promise.resolve(false);
        if (name === "launch_at_login") return Promise.resolve(false);
        if (name === "set_overlay_visible" || name === "set_voice_shortcut" || name === "set_voice_shortcut_suspended") {
          return Promise.resolve(args.spec ?? false);
        }
        return Promise.resolve(null);
      },
    },
    event: {listen(name, fn) { events[name] = fn; return () => {}; }},
  };

  class Option {
    constructor(text, value) { this.text = text; this.value = value ?? text; }
  }

  const sandbox = {
    crypto: crypto.webcrypto,
    TextEncoder,
    Option,
    Blob,
    btoa,
    atob,
    Uint8Array,
    Int16Array,
    Float32Array,
    Promise,
    Set,
    Array,
    Object,
    Number,
    String,
    Boolean,
    JSON,
    Math,
    Date,
    Error,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    requestAnimationFrame: () => {},
    performance: {now: () => Date.now()},
    window: {__TAURI__: tauri, addEventListener(k, fn) { events["win:" + k] = fn; }},
    navigator: {mediaDevices: mediaDevicesImpl},
    document: {
      hidden: false,
      addEventListener(k, fn) { events["doc:" + k] = fn; },
      removeEventListener() {},
      getElementById,
      createElement: tag => makeEl(tag),
      querySelector(sel) {
        if (sel === "h1" || sel === "article") return makeEl(sel);
        if (sel === '[data-jump="1"]') return makeEl("jump1");
        return makeEl(sel);
      },
      querySelectorAll(sel) {
        if (sel === "nav button") return navButtons;
        if (sel === "section") return sections;
        return [];
      },
    },
    addEventListener(k, fn) { events[k] = fn; },
    removeEventListener() {},
    localStorage: {
      getItem: k => (k in storage ? storage[k] : null),
      setItem: (k, v) => { storage[k] = String(v); },
      removeItem: k => { delete storage[k]; },
    },
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(src, sandbox);
  return {ids, events, storage, sandbox, navButtons};
}

function flushMicrotasks() {
  return new Promise(resolve => setTimeout(resolve, 25));
}

(async () => {
  const WASAPI_DEFAULT = "{0.0.1.00000000}.{11111111-1111-1111-1111-111111111111}";
  const WASAPI_USB = "{0.0.1.00000000}.{22222222-2222-2222-2222-222222222222}";
  const HASH_DEFAULT = await sha256Hex(WASAPI_DEFAULT);
  const HASH_USB = await sha256Hex(WASAPI_USB);

  // 1. micProfileId MUST use WASAPI IMMDevice::GetId() exclusively and NEVER hash WebView2 deviceId.
  {
    const reqs = [];
    const h = createSettingsHarness({
      nativeDevicesImpl: async ({deviceId, deviceLabel}) => {
        if (!deviceId) {
          return [
            {id: WASAPI_DEFAULT, name: "Built-in Mic", isDefault: true, selected: true},
            {id: WASAPI_USB, name: "USB Podcast Mic", isDefault: false, selected: false},
          ];
        }
        if (deviceLabel === "USB Podcast Mic") {
          return [
            {id: WASAPI_DEFAULT, name: "Built-in Mic", isDefault: true, selected: false},
            {id: WASAPI_USB, name: "USB Podcast Mic", isDefault: false, selected: true},
          ];
        }
        // Unmatched WebView2 deviceId (e.g. disconnected or opaque) -> no selected entry.
        return [
          {id: WASAPI_DEFAULT, name: "Built-in Mic", isDefault: true, selected: false},
        ];
      },
      requestImpl: async req => {
        reqs.push(req);
        if (req.op === "voice_profile") {
          const enrolled = req.micProfile === HASH_USB;
          return {enrolled, enabled: enrolled, broken: false, migrated: false, modelReady: true, micUid: req.micProfile || "default"};
        }
        if (req.op === "mic_profile") return {sensitivity_mode: "auto", calibrated: false};
        if (req.op === "whoami") return {signed: true, name: "Test", credits: 10, debt: 0};
        return {};
      },
      mediaDevicesImpl: {
        enumerateDevices: async () => [
          {kind: "audioinput", deviceId: "webview2-ephemeral-usb", label: "USB Podcast Mic"},
          {kind: "audioinput", deviceId: "webview2-unmatched-ghost", label: "Ghost Mic"},
        ],
        addEventListener() {},
      },
    });
    await flushMicrotasks();

    // Initial default mic resolves to WASAPI default GUID hash (NOT raw "default" when WASAPI is present).
    const firstVp = reqs.filter(r => r.op === "voice_profile").at(-1);
    assert.equal(firstVp.micProfile, HASH_DEFAULT, "default mic must resolve to canonical WASAPI GUID hash");
    assert.equal(h.ids.ownerOnly.checked, false);

    // Switch #micDevice to USB mic -> voice_profile queries HASH_USB, NOT sha256("webview2-ephemeral-usb"),
    // and updates active-mic hint + enrolled state.
    reqs.length = 0;
    h.ids.micDevice.value = "webview2-ephemeral-usb";
    await h.ids.micDevice.onchange();
    await flushMicrotasks();
    const usbVp = reqs.filter(r => r.op === "voice_profile").at(-1);
    assert.equal(usbVp.micProfile, HASH_USB, "USB mic must resolve to WASAPI GUID hash");
    assert.notEqual(usbVp.micProfile, await sha256Hex("webview2-ephemeral-usb"));
    assert.equal(h.ids.ownerOnly.checked, true, "USB mic enrolled state must be reflected immediately");
    assert.match(h.ids.voiceMicHint.textContent, /USB Podcast Mic/);
    assert.equal(h.ids.voiceMicHint.hidden, false);

    // Switch #micDevice to an unmatched WebView2 device -> MUST fall back to "default", NEVER hash WebView2 deviceId.
    reqs.length = 0;
    h.ids.micDevice.value = "webview2-unmatched-ghost";
    await h.ids.micDevice.onchange();
    await flushMicrotasks();
    const ghostVp = reqs.filter(r => r.op === "voice_profile").at(-1);
    assert.equal(ghostVp.micProfile, "default", "unmatched WebView2 deviceId must fall back to default, never hash WebView2 ID");
  }

  // 2. Stale status response + pendingSelect queueing during mutating op (1:1 Mac SpeakerProfileController.swift).
  {
    const reqs = [];
    let resolveToggle = null;
    let resolveSlowStatus = null;
    const h = createSettingsHarness({
      nativeDevicesImpl: async ({deviceId, deviceLabel}) => [
        {id: WASAPI_DEFAULT, name: "Built-in Mic", isDefault: true, selected: !deviceId},
        {id: WASAPI_USB, name: "USB Podcast Mic", isDefault: false, selected: deviceLabel === "USB Podcast Mic"},
      ],
      requestImpl: async req => {
        reqs.push(req);
        if (req.op === "voice_profile") {
          if (req.action === "toggle") {
            return await new Promise(resolve => { resolveToggle = resolve; });
          }
          if (req.action === "status" && req.micProfile === HASH_DEFAULT && resolveSlowStatus === null && reqs.filter(r => r.op === "voice_profile").length === 1) {
            return await new Promise(resolve => { resolveSlowStatus = resolve; });
          }
          return {enrolled: true, enabled: req.micProfile === HASH_USB, broken: false, migrated: false, modelReady: true, micUid: req.micProfile};
        }
        if (req.op === "mic_profile") return {sensitivity_mode: "auto", calibrated: false};
        if (req.op === "whoami") return {signed: true, name: "Test", credits: 10, debt: 0};
        return {};
      },
      mediaDevicesImpl: {
        enumerateDevices: async () => [{kind: "audioinput", deviceId: "wv-usb", label: "USB Podcast Mic"}],
        addEventListener() {},
      },
    });
    await flushMicrotasks();
    // While initial HASH_DEFAULT status is in flight, switch to USB mic.
    h.ids.micDevice.value = "wv-usb";
    await h.ids.micDevice.onchange();
    await flushMicrotasks();
    assert.equal(h.ids.ownerOnly.checked, true);
    // Late stale response from HASH_DEFAULT must NOT overwrite USB mic's enabled=true UI!
    resolveSlowStatus({enrolled: false, enabled: false, broken: false, migrated: false, modelReady: true, micUid: HASH_DEFAULT});
    await flushMicrotasks();
    assert.equal(h.ids.ownerOnly.checked, true, "stale status response for old mic must be ignored");

    // Start a mutating toggle on USB mic, then switch back to default while toggle is in flight.
    reqs.length = 0;
    h.ids.ownerOnly.checked = false;
    const togglePromise = h.ids.ownerOnly.onchange();
    await flushMicrotasks();
    assert.equal(reqs.filter(r => r.op === "voice_profile" && r.action === "toggle").at(-1).micProfile, HASH_USB);

    // Switch back to default while toggle is still in flight -> must queue, NOT fire status yet.
    h.ids.micDevice.value = "";
    await h.ids.micDevice.onchange();
    await flushMicrotasks();
    assert.equal(reqs.filter(r => r.op === "voice_profile" && r.action === "status").length, 0, "must queue mic switch until mutating toggle completes");

    // Finish the USB toggle -> queued pendingSelect runs status for HASH_DEFAULT.
    resolveToggle({enrolled: true, enabled: false, broken: false, migrated: false, modelReady: true, micUid: HASH_USB});
    await togglePromise;
    await flushMicrotasks();
    const afterStatus = reqs.filter(r => r.op === "voice_profile" && r.action === "status").at(-1);
    assert.equal(afterStatus?.micProfile, HASH_DEFAULT, "queued mic switch must execute after mutating op completes");
  }

  // A pending calibration save must not reselect the previous default microphone.
  {
    let selected = {id: WASAPI_DEFAULT, name: "Desk A"};
    const listeners = [], reads = [];
    let finish, writingFor;
    const processor = {connect() {}, disconnect() {}};
    const track = {label: "Desk A", stop() {}};
    const h = createSettingsHarness({
      nativeDevicesImpl: async () => [{...selected, isDefault: true, selected: true}],
      mediaDevicesImpl: {
        enumerateDevices: async () => [],
        getUserMedia: async () => ({getAudioTracks: () => [track], getTracks: () => [track]}),
        addEventListener(name, f) { if (name === "devicechange") listeners.push(f); },
      },
      requestImpl: async req => {
        if (req.op === "mic_profile" && req.action === "calibrate") {
          writingFor = [req.micProfile, req.updateSpeaker];
          return new Promise(resolve => { finish = resolve; });
        }
        if (req.op === "voice_profile") reads.push(req.micProfile);
        return {micUid: req.micProfile, modelReady: true};
      },
    });
    h.sandbox.AudioContext = class {
      sampleRate = 24000;
      async resume() {}
      async close() {}
      createMediaStreamSource() { return {connect() {}, disconnect() {}}; }
      createScriptProcessor() { return processor; }
    };
    h.navButtons[1].click();
    h.ids.tabs.children[1].click();
    await flushMicrotasks();
    h.ids.micSync.checked = true;
    h.ids.micCalibrate.click();
    await flushMicrotasks();
    assert.equal(typeof processor.onaudioprocess, "function");
    processor.onaudioprocess({inputBuffer: {getChannelData: () => new Float32Array(13 * 24000)}});
    assert.ok(finish);
    assert.deepEqual(writingFor, [HASH_DEFAULT, true]);
    selected = {id: WASAPI_USB, name: "Desk B"};
    for (const f of listeners) await f();
    await flushMicrotasks();
    assert.equal(reads.at(-1), HASH_USB);
    finish({calibrated: true});
    await flushMicrotasks();
    assert.equal(reads.at(-1), HASH_USB);
    assert.match(h.ids.voiceMicHint.textContent, /Desk B/);
  }

  // 3. Single-shot voice dictation passes canonical WASAPI micProfile to request("voice", ...).
  {
    const voiceReqs = [];
    const events = {};
    const ids = {};
    const getElementById = id => id === "settings" ? null : (ids[id] ??= makeEl(id));
    let recorder = null;
    vm.runInNewContext(src, {
      crypto: crypto.webcrypto,
      TextEncoder,
      Blob,
      btoa,
      Uint8Array,
      Int16Array,
      Float32Array,
      requestAnimationFrame() {},
      setTimeout,
      clearTimeout,
      window: {
        __TAURI__: {
          core: {
            invoke(name, args = {}) {
              if (name === "official_build") return {then(fn) { fn(false); }};
              if (name === "native_mic_devices") {
                return Promise.resolve([{id: WASAPI_USB, name: "USB Podcast Mic", isDefault: false, selected: true}]);
              }
              if (name === "request") {
                voiceReqs.push(args.req);
                return Promise.resolve({text: "打开记事本"});
              }
              return Promise.resolve(null);
            },
          },
          event: {listen(name, fn) { events[name] = fn; }},
        },
      },
      navigator: {
        mediaDevices: {
          getUserMedia: async () => {
            const track = {label: "USB Podcast Mic", readyState: "live", enabled: true, addEventListener() {}, removeEventListener() {}, stop() {}};
            return {getTracks: () => [track], getAudioTracks: () => [track]};
          },
        },
      },
      MediaRecorder: class {
        start() { this.state = "recording"; recorder = this; }
        stop() { this.state = "inactive"; queueMicrotask(() => this.onstop()); }
      },
      OfflineAudioContext: class {
        async decodeAudioData() { return {getChannelData: () => Float32Array.of(0.5, 0.5)}; }
      },
      document: {getElementById},
      addEventListener(k, fn) { events[k] = fn; },
      localStorage: {
        getItem: k => k === "prefs-oss" ? JSON.stringify({provider: "ollama", ollamaModel: "qwen3-vl:4b-instruct", speech: "local", scope: "screen", target: "pointer", label: "屏", micDevice: "wv-usb"}) : null,
        setItem() {},
      },
    });
    await ids.mic.onclick({isTrusted: true});
    await flushMicrotasks();
    recorder.stop();
    await flushMicrotasks();
    const voiceCall = voiceReqs.find(r => r.op === "voice");
    assert.ok(voiceCall, "voice request should be dispatched");
    assert.equal(voiceCall.micProfile, HASH_USB, "single-shot voice must pass canonical WASAPI micProfile");
  }

  console.log("PASS per-mic WASAPI UID isolation, stale-status guard, pendingSelect queueing, and single-shot voice micProfile");
})().catch(e => {
  console.error(e);
  process.exitCode = 1;
});
