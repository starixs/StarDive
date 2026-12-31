(function () {
  "use strict";

  const cfg = window.STARDIVE_CONFIG;
  let slideIdx = 0;
  let timer = 0;

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function assetBase() {
    return document.body.dataset.root || ".";
  }

  function modeBase() {
    return document.body.dataset.modeBase || "./product/mode/";
  }

  function renderDownloadButtons(site) {
    const isCn = site.getRegion() === "cn" || site.getLang() === "zh";
    const macBtn = document.getElementById("prodMacBtn");
    const winBtn = document.getElementById("prodWinBtn");
    if (macBtn) macBtn.href = isCn ? cfg.defaults.mac.ossUrl : cfg.defaults.mac.githubUrl;
    if (winBtn) winBtn.href = isCn ? cfg.defaults.win.ossUrl : cfg.defaults.win.githubUrl;
  }

  function renderModes(site) {
    const grid = document.getElementById("prodModesGrid");
    if (!grid) return;
    const modes = site.t("prodModes") || [];
    const domainParam = new URLSearchParams(window.location.search).get("domain");
    const q = domainParam ? `?domain=${encodeURIComponent(domainParam)}` : "";
    const base = modeBase();
    grid.innerHTML = modes
      .map(
        (m, i) => `
      <a class="mode-card" href="${base}${q}#${i + 1}">
        <span class="mode-badge" aria-hidden="true">${escapeHtml(m.num)}</span>
        <h3>${escapeHtml(m.title)}</h3>
        <p class="mode-card-lead">${escapeHtml(m.lead)}</p>
        <p>${escapeHtml(m.desc)}</p>
      </a>`
      )
      .join("");
  }

  function renderAlbumSlide(site) {
    const img = document.getElementById("prodAlbumImg");
    const cap = document.getElementById("prodAlbumCaption");
    const dots = document.querySelectorAll("[data-album-dot]");
    const slides = site.t("prodAlbumSlides") || [];
    const isNarrow = window.matchMedia("(max-width: 600px)").matches;
    const kind = isNarrow ? "tall" : "wide";
    if (img) {
      img.src = `${assetBase()}/assets/img/album/${kind}-${slideIdx + 1}.webp`;
      img.alt = slides[slideIdx] || `StarDive photo album demo step ${slideIdx + 1}`;
      img.style.aspectRatio = isNarrow ? "27 / 32" : "16 / 9";
    }
    if (cap) {
      cap.textContent = slides[slideIdx] || "";
    }
    dots.forEach((btn, idx) => {
      const active = idx === slideIdx;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    });
  }

  function renderFaqs(site) {
    const list = document.getElementById("prodFaqList");
    if (!list) return;
    const openStates = Array.from(list.querySelectorAll("details")).map((d) => d.open);
    const faqs = site.t("prodFaqs") || [];
    list.innerHTML = faqs
      .map(
        (item, idx) => `
      <details class="faq-item"${idx === 0 || openStates[idx] ? " open" : ""}>
        <summary>
          <span>${escapeHtml(item.q)}</span>
          <span class="faq-plus" aria-hidden="true">+</span>
        </summary>
        <div class="faq-answer">${escapeHtml(item.a)}</div>
      </details>`
      )
      .join("");
  }

  function restartAutoplay(site) {
    clearInterval(timer);
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    timer = setInterval(() => {
      slideIdx = (slideIdx + 1) % 5;
      renderAlbumSlide(site);
    }, 3600);
  }

  document.addEventListener("DOMContentLoaded", () => {
    const site = window.StarDiveSite;
    if (!site) return;

    document.querySelectorAll("[data-album-dot]").forEach((btn) => {
      btn.addEventListener("click", () => {
        slideIdx = Number(btn.dataset.albumDot) || 0;
        renderAlbumSlide(site);
        restartAutoplay(site);
      });
    });

    const prevBtn = document.getElementById("prodAlbumPrev");
    const nextBtn = document.getElementById("prodAlbumNext");
    if (prevBtn) {
      prevBtn.addEventListener("click", () => {
        slideIdx = (slideIdx + 4) % 5;
        renderAlbumSlide(site);
        restartAutoplay(site);
      });
    }
    if (nextBtn) {
      nextBtn.addEventListener("click", () => {
        slideIdx = (slideIdx + 1) % 5;
        renderAlbumSlide(site);
        restartAutoplay(site);
      });
    }

    const mq = window.matchMedia("(max-width: 600px)");
    if (mq.addEventListener) mq.addEventListener("change", () => renderAlbumSlide(site));

    const rerender = () => {
      renderDownloadButtons(site);
      renderModes(site);
      renderAlbumSlide(site);
      renderFaqs(site);
    };

    site.onLangChange(rerender);
    rerender();
    restartAutoplay(site);
  });
})();
