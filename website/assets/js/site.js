(function () {
  "use strict";

  const cfg = window.STARDIVE_CONFIG;
  const dict = window.STARDIVE_I18N;
  const params = new URLSearchParams(window.location.search);

  function detectRegion() {
    const forced = (params.get("domain") || params.get("region") || "").toLowerCase();
    if (forced === "cc" || forced === "cn") return "cn";
    if (forced === "ai" || forced === "global") return "global";
    const host = (window.location.hostname || "").toLowerCase();
    if (host === "stardive.cc" || host.endsWith(".stardive.cc")) return "cn";
    return "global";
  }

  function detectInitialLang(region) {
    const q = (params.get("lang") || "").toLowerCase();
    if (q === "zh" || q === "zh-cn") return "zh";
    if (q === "en") return "en";
    try {
      const saved = localStorage.getItem("stardive_lang");
      if (saved === "zh" || saved === "en") return saved;
    } catch (_) {}
    if (region === "cn") return "zh";
    return "en";
  }

  function detectOS() {
    const ua = (navigator.userAgent || "").toLowerCase();
    const plat = ((navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "").toLowerCase();
    if (plat.includes("mac") || ua.includes("mac os")) return "mac";
    if (plat.includes("win") || ua.includes("windows")) return "win";
    return "other";
  }

  const region = detectRegion();
  let currentLang = detectInitialLang(region);
  const detectedOS = detectOS();
  const listeners = new Set();

  function t(key) {
    const pack = dict[currentLang] || dict.en;
    return key in pack ? pack[key] : (dict.en[key] ?? "");
  }

  function showToast(msg) {
    let el = document.getElementById("sdToast");
    if (!el) {
      el = document.createElement("div");
      el.id = "sdToast";
      el.className = "toast";
      el.setAttribute("role", "status");
      el.setAttribute("aria-live", "polite");
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), 2200);
  }

  async function copyText(text, successMsg) {
    try {
      await navigator.clipboard.writeText(text);
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    showToast(successMsg || t("dlCopied"));
  }

  function resolveMetaKeys(pageType) {
    if (pageType === "download") return ["metaDlTitle", "metaDlDesc"];
    if (pageType === "product") return ["metaProductTitle", "metaProductDesc"];
    if (pageType === "opensource") return ["metaOsTitle", "metaOsDesc"];
    return ["metaHomeTitle", "metaHomeDesc"];
  }

  function applyCommonTranslations() {
    document.documentElement.lang = currentLang === "zh" ? "zh-CN" : "en";
    const pageType = document.body.dataset.page || "home";
    const [titleKey, descKey] = resolveMetaKeys(pageType);
    document.title = t(titleKey);
    const descEl = document.querySelector('meta[name="description"]');
    if (descEl) {
      descEl.setAttribute("content", t(descKey));
    }

    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.dataset.i18n;
      const val = t(key);
      if (typeof val === "string") el.textContent = val;
    });

    document.querySelectorAll("[data-i18n-src-en]").forEach((el) => {
      const src = currentLang === "zh" ? el.dataset.i18nSrcZh : el.dataset.i18nSrcEn;
      if (src && el.getAttribute("src") !== src) el.setAttribute("src", src);
    });

    // Dual-domain compliance footer: show CN copyright on stardive.cc / Chinese view.
    // Keep #footerIcp hidden until stardive.cc completes its own ICP filing (do not display starixs.com's ICP number on stardive.cc).
    const showCnFooter = region === "cn" || currentLang === "zh";
    const SHOW_STARDIVE_CC_ICP = false;
    const icpEl = document.getElementById("footerIcp");
    const copyEl = document.getElementById("footerCopyright");
    if (icpEl) icpEl.hidden = !(showCnFooter && SHOW_STARDIVE_CC_ICP);
    if (copyEl) copyEl.textContent = showCnFooter ? t("footerCopyrightCn") : t("footerCopyrightGlobal");

    listeners.forEach((fn) => fn(currentLang, region, detectedOS));
  }

  function setLang(next) {
    if (next !== "en" && next !== "zh") return;
    currentLang = next;
    try {
      localStorage.setItem("stardive_lang", next);
    } catch (_) {}
    applyCommonTranslations();
  }

  function initHeaderInteractions() {
    const forcedDomain = params.get("domain");
    if (forcedDomain) {
      document.querySelectorAll('a[href^="./"], a[href^="../"]').forEach((a) => {
        const href = a.getAttribute("href");
        if (!href || href.includes("domain=")) return;
        const [basePart, hashPart] = href.split("#");
        const sep = basePart.includes("?") ? "&" : "?";
        a.setAttribute("href", `${basePart}${sep}domain=${encodeURIComponent(forcedDomain)}${hashPart ? "#" + hashPart : ""}`);
      });
    }

    document.querySelectorAll("[data-lang-toggle]").forEach((btn) => {
      btn.addEventListener("click", () => setLang(currentLang === "zh" ? "en" : "zh"));
    });

    const menuBtn = document.getElementById("menuBtn");
    const drawer = document.getElementById("mobileDrawer");
    if (menuBtn && drawer) {
      menuBtn.addEventListener("click", () => {
        const open = drawer.classList.toggle("open");
        menuBtn.setAttribute("aria-expanded", String(open));
      });
      drawer.querySelectorAll("a").forEach((a) => {
        a.addEventListener("click", () => {
          drawer.classList.remove("open");
          menuBtn.setAttribute("aria-expanded", "false");
        });
      });
    }

    document.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.copyTarget
          ? document.querySelector(btn.dataset.copyTarget)?.textContent?.trim()
          : btn.dataset.copy;
        if (target) copyText(target, t("dlCopied"));
      });
    });
  }

  function fetchGithubStats() {
    const starEls = document.querySelectorAll("[data-gh-stars]");
    const forkEls = document.querySelectorAll("[data-gh-forks]");
    if (!starEls.length && !forkEls.length) return;
    const cacheKey = "stardive_gh_repo_stats";
    try {
      const cached = JSON.parse(sessionStorage.getItem(cacheKey) || "null");
      if (cached && Date.now() - cached.ts < 600000 && cached.stars) {
        starEls.forEach((el) => (el.textContent = formatCount(cached.stars)));
        if (cached.forks) forkEls.forEach((el) => (el.textContent = formatCount(cached.forks)));
        return;
      }
    } catch (_) {}

    fetch(`https://api.github.com/repos/${cfg.repo}`, { headers: { Accept: "application/vnd.github+json" } })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data && typeof data.stargazers_count === "number") {
          const stars = data.stargazers_count;
          const forks = typeof data.forks_count === "number" ? data.forks_count : 0;
          starEls.forEach((el) => (el.textContent = formatCount(stars)));
          if (forks) forkEls.forEach((el) => (el.textContent = formatCount(forks)));
          try {
            sessionStorage.setItem(cacheKey, JSON.stringify({ stars, forks, ts: Date.now() }));
          } catch (_) {}
        }
      })
      .catch(() => {});
  }

  function formatCount(n) {
    return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
  }

  function initReveal() {
    const nodes = document.querySelectorAll("[data-reveal]");
    if (!nodes.length) return;
    if (!("IntersectionObserver" in window) || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      nodes.forEach((n) => n.classList.add("revealed"));
      return;
    }
    const io = new IntersectionObserver(
      (entries) => {
        entries.forEach((e) => {
          if (e.isIntersecting) {
            e.target.classList.add("revealed");
            io.unobserve(e.target);
          }
        });
      },
      { threshold: 0.08 }
    );
    nodes.forEach((n) => io.observe(n));
  }

  window.StarDiveSite = {
    getLang: () => currentLang,
    getRegion: () => region,
    getOS: () => detectedOS,
    setLang,
    t,
    onLangChange: (fn) => listeners.add(fn),
    copyText,
    showToast
  };

  function initBrandMarks() {
    const RIM_D = [
      "M278 74 C355 75 432 111 476 187",
      "C484 201 482 219 487 231",
      "C498 256 504 283 503 311 C503 432 396 526 278 527 C219 527 167 501 118 463",
      "C98 447 79 407 68 379",
      "C58 353 53 328 52 299 C52 176 153 75 278 74 Z"
    ].join(" ");
    const BODY_PATHS =
      '<path d="M476 187C432 111 355 75 278 74 153 75 52 176 52 299 53 328 58 353 68 379 82 367 94 358 106 347 99 335 96 322 96 310 97 193 187 96 304 96 371 96 433 126 476 187Z"/>' +
      '<path d="M313 266C325 280 333 295 344 307 351 318 361 314 371 309 409 284 449 256 487 231 498 256 504 283 503 311 503 432 396 526 278 527 219 527 167 501 118 463 160 493 200 506 249 506 349 504 448 435 441 324 441 315 432 319 426 322 400 340 374 361 344 375 319 380 293 347 278 330 290 308 302 288 313 266Z"/>' +
      '<path d="M83 416C107 398 130 384 149 360 185 310 220 253 253 200 257 191 258 187 249 183 239 183 231 181 220 181 217 180 216 173 220 173 255 169 290 167 326 163 344 161 336 185 330 193 286 267 235 336 185 406 167 430 138 444 109 450 104 444 100 438 96 432.5 91 426 88 421 83 416Z"/>' +
      '<path fill="#596bd0" d="M412 162.4C412 185.696 430.304 204 453.6 204C430.304 204 412 222.304 412 245.6C412 222.304 393.696 204 370.4 204C393.696 204 412 185.696 412 162.4Z"/>';

    function buildMarkSvg(uid, animated) {
      const wrap = document.createElement("span");
      wrap.innerHTML =
        `<svg xmlns="http://www.w3.org/2000/svg" viewBox="16 38 524 524" class="sd-brand-mark" aria-hidden="true" focusable="false">` +
        `<defs><linearGradient id="sd-ink-${uid}" gradientUnits="userSpaceOnUse" x1="111" y1="81" x2="426" y2="503">` +
        `<stop stop-color="#5776c0"/><stop offset=".5" stop-color="#4456a1"/><stop offset="1" stop-color="#514283"/></linearGradient>` +
        (animated
          ? `<radialGradient id="sd-glow-${uid}"><stop stop-color="#fff"/><stop offset=".18" stop-color="#ebfaff"/><stop offset=".32" stop-color="#80cfff" stop-opacity="1"/><stop offset=".53" stop-color="#567dff" stop-opacity=".68"/><stop offset="1" stop-color="#586bea" stop-opacity="0"/></radialGradient>`
          : "") +
        `</defs><g fill="url(#sd-ink-${uid})">${BODY_PATHS}</g>` +
        (animated
          ? `<g class="sd-brand-trace" opacity="0" fill="none" stroke-linecap="round" stroke-linejoin="round">` +
            `<polyline stroke="#728dff" stroke-width="21" opacity=".54"/>` +
            `<polyline stroke="#87caff" stroke-width="12" opacity=".98"/>` +
            `<polyline stroke="#f2ffff" stroke-width="6"/>` +
            `<circle class="sd-glide-aura" r="69" fill="url(#sd-glow-${uid})"/>` +
            `<circle class="sd-glide-point" r="19" fill="#fff" stroke="#b5e6ff" stroke-width="3"/></g>`
          : "") +
        `</svg>`;
      return wrap.firstElementChild;
    }

    let sampler = null;
    function getSampler() {
      if (sampler) return sampler;
      const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
      p.setAttribute("d", RIM_D);
      const len = p.getTotalLength();
      const n = Math.max(1, Math.ceil(len / 1.8));
      const pts = Array.from({ length: n }, (_, i) => p.getPointAtLength((i * len) / n));
      sampler = (dist) => {
        const t = (((dist % 1) + 1) % 1) * n;
        const idx = Math.floor(t);
        const frac = t - idx;
        const a = pts[idx % n];
        const b = pts[(idx + 1) % n];
        return [(a.x + (b.x - a.x) * frac).toFixed(2), (a.y + (b.y - a.y) * frac).toFixed(2)];
      };
      return sampler;
    }

    let seq = 0;
    document.querySelectorAll(".brand img").forEach((img) => {
      const animated = Boolean(img.closest(".site-header"));
      const svg = buildMarkSvg(++seq, animated);
      if (!svg) return;
      img.replaceWith(svg);
      if (!animated) return;
      const g = svg.querySelector(".sd-brand-trace");
      const aura = g && g.querySelector(".sd-glide-aura");
      const dot = g && g.querySelector(".sd-glide-point");
      const tails = g ? g.querySelectorAll("polyline") : [];
      if (!g || !aura || !dot || tails.length < 3) return;
      const reduce = window.matchMedia("(prefers-reduced-motion: reduce)");
      const rim = getSampler();
      let frame = 0;
      let last = 0;
      let elapsed = 0;
      let visible = true;

      function paint(ms) {
        const t = (ms % 10000) / 10000 + 0.05;
        const [x, y] = rim(t);
        aura.setAttribute("cx", x);
        aura.setAttribute("cy", y);
        dot.setAttribute("cx", x);
        dot.setAttribute("cy", y);
        const pts = Array.from({ length: 24 }, (_, i) => rim(t - i / 288).join(","));
        tails[0].setAttribute("points", pts.join(" "));
        tails[1].setAttribute("points", pts.slice(0, 17).join(" "));
        tails[2].setAttribute("points", pts.slice(0, 9).join(" "));
        g.setAttribute("opacity", "1");
      }

      function tick(now) {
        if (!last || now - last >= 1000 / 60 - 1) {
          elapsed += last ? Math.min(now - last, 64) : 0;
          last = now;
          paint(elapsed);
        }
        frame = window.requestAnimationFrame(tick);
      }

      function schedule() {
        if (document.hidden || reduce.matches || !visible) {
          if (frame) {
            window.cancelAnimationFrame(frame);
            frame = 0;
          }
          last = 0;
          if (reduce.matches) g.setAttribute("opacity", "0");
          return;
        }
        if (!frame) frame = window.requestAnimationFrame(tick);
      }

      if ("IntersectionObserver" in window) {
        new IntersectionObserver((entries) => {
          visible = entries[entries.length - 1] ? entries[entries.length - 1].isIntersecting : true;
          schedule();
        }).observe(svg);
      }
      if (reduce.addEventListener) reduce.addEventListener("change", schedule);
      document.addEventListener("visibilitychange", schedule);
      schedule();
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initBrandMarks();
    initHeaderInteractions();
    applyCommonTranslations();
    initReveal();
    fetchGithubStats();
  });
})();
