// Offline Edge test using the shipped widget and a synthetic Tauri transport.
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { chromium } = require("playwright");

(async () => {
  const browser = await chromium.launch({ channel: process.platform === "win32" ? "msedge" : "chrome" });
  try {
    const page = await browser.newPage({ viewport: { width: 320, height: 240 }, deviceScaleFactor: 1.25, locale: "zh-CN" });
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    await page.clock.install({ time: new Date("2025-01-01T00:00:00Z") });
    await page.clock.pauseAt(new Date("2025-01-01T00:00:01Z"));
    await page.addInitScript(() => {
      window.layouts = [];
      window.handlers = {};
      window.__TAURI__ = {
        core: { invoke(name, args){ if (name === "pinned_layout") layouts.push(args.visible); } },
        event: { listen(name, callback){ handlers[name] = callback; } },
      };
    });
    await page.goto(pathToFileURL(path.resolve(__dirname, "../ui/pinned.html")).href);
    const mount = type => page.evaluate(type => handlers.ui_surface({ payload: {
      op: "upsert", surface_id: "sample", placement: "corner_pill", lifecycle: "pinned",
      fallback_text: "计时",
      components: [
        { id: "root", type: "Row", children: ["clock", "pause", "close"] },
        type === "Countdown" ? { id: "clock", type, duration_ms: 2000, sound_on_end: false } : { id: "clock", type },
        { id: "pause", type: "Button", label: "暂停", local_op: { op: "toggle_pause", target: "clock" } },
        { id: "close", type: "Button", label: "关闭", local_op: { op: "dismiss", target: "surface" } },
      ],
    }}), type);
    const layouts = () => page.evaluate(() => window.layouts);
    const close = page.locator('button[title="关闭"]');
    const pause = page.locator('button[title="暂停"]');
    async function pressAcrossTick(button, ms, duringPress){
      const box = await button.boundingBox();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      if (duringPress) await duringPress();
      await page.clock.runFor(ms);
      await page.mouse.up();
    }

    // Closing before the initial layout frame must not show an empty window.
    await mount("Countdown");
    await close.evaluate(b => b.click());
    await page.clock.runFor(50);
    assert.deepEqual(await layouts(), [false]);
    await page.evaluate(() => { layouts.length = 0; });

    await mount("Countdown");
    await page.clock.runFor(1000);
    assert.equal(await page.locator(".sf-clock").textContent(), "00:01");
    assert.equal(await page.locator(".sf-progress-fill").evaluate(e => e.style.width), "50%");
    assert.deepEqual(await layouts(), [true]);
    // Sibling windows save unrelated settings in the same preferences object.
    await pressAcrossTick(pause, 150, () => page.evaluate(() => {
      const key = globalThis.__STARDIVE_PREF_KEY__;
      const newValue = JSON.stringify({ drawingOn: false });
      localStorage.setItem(key, newValue);
      dispatchEvent(new StorageEvent("storage", { key, newValue }));
    }));
    assert.equal(await pause.textContent(), "继续");
    await pause.evaluate(b => b.click());
    await page.clock.runFor(800);
    assert.equal(await pause.textContent(), "暂停");
    await pressAcrossTick(close, 150); // Includes the final tick.
    assert.equal(await close.count(), 0);
    assert.equal((await layouts()).at(-1), false);

    await mount("Countdown");
    await page.clock.runFor(2100);
    assert.equal(await pause.textContent(), "重来");
    assert.equal(await page.locator(".sf-card.is-finished .sf-label").textContent(), "时间到");
    await pause.evaluate(b => b.click());
    await pressAcrossTick(close, 150);
    assert.equal(await close.count(), 0);

    await mount("Stopwatch");
    assert.equal(await page.locator(".sf-label").textContent(), "计时");
    await page.evaluate(() => {
      const key = globalThis.__STARDIVE_PREF_KEY__;
      const newValue = JSON.stringify({ uiLanguage: "en" });
      localStorage.setItem(key, newValue);
      dispatchEvent(new StorageEvent("storage", { key, newValue }));
    });
    assert.equal(await page.locator(".sf-label").textContent(), "Stopwatch");
    await page.clock.runFor(1200);
    assert.equal(await page.locator(".sf-clock").textContent(), "00:01");
    await pressAcrossTick(close, 150);
    assert.equal(await close.count(), 0);
    assert.deepEqual(errors, []);
    console.log("PASS pinned countdown and stopwatch clicks across ticks, finish, restart and pending layout");
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
