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

  document.addEventListener("DOMContentLoaded", () => {
    initHeaderInteractions();
    applyCommonTranslations();
    initReveal();
    fetchGithubStats();
  });
})();
