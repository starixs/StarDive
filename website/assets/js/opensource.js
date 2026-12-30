(function () {
  "use strict";

  let activeTour = 0;

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderPledges(site) {
    const grid = document.getElementById("osPledgeGrid");
    if (!grid) return;
    const items = site.t("osPledges") || [];
    grid.innerHTML = items
      .map(
        (p) => `
      <article class="pledge-card">
        <h3>${escapeHtml(p.title)}</h3>
        <p>${escapeHtml(p.desc)}</p>
      </article>`
      )
      .join("");
  }

  function renderTour(site) {
    const tabsWrap = document.getElementById("osTourTabs");
    const titleEl = document.getElementById("osTourTitle");
    const descEl = document.getElementById("osTourDesc");
    const tabs = site.t("osTourTabs") || [];
    if (!tabsWrap || !tabs.length) return;

    tabsWrap.innerHTML = tabs
      .map(
        (tab, i) => `
      <button type="button" class="tour-tab-btn${i === activeTour ? " active" : ""}" data-tour-tab="${i}" aria-pressed="${i === activeTour}">
        <span class="tour-tab-num">${escapeHtml(tab.num)}</span>
        <span>${escapeHtml(tab.label)}</span>
      </button>`
      )
      .join("");

    tabsWrap.querySelectorAll("[data-tour-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTour = Number(btn.dataset.tourTab) || 0;
        renderTour(site);
      });
    });

    const cur = tabs[activeTour] || tabs[0];
    if (titleEl) titleEl.textContent = cur.title;
    if (descEl) descEl.textContent = cur.desc;

    document.querySelectorAll("[data-tour-media]").forEach((el) => {
      const idx = Number(el.dataset.tourMedia);
      el.hidden = idx !== activeTour;
    });
    const tourVideo = document.getElementById("osTourVideo");
    if (tourVideo) {
      if (activeTour === 0 && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        tourVideo.play().catch(() => {});
      } else {
        tourVideo.pause();
      }
    }
  }

  function renderTableBody(id, rows, highlightCol) {
    const tbody = document.getElementById(id);
    if (!tbody || !Array.isArray(rows)) return;
    tbody.innerHTML = rows
      .map(
        (r) =>
          "<tr>" +
          r
            .map((cell, i) =>
              i === highlightCol
                ? `<td class="col-stardive"><strong>${escapeHtml(cell)}</strong></td>`
                : `<td>${escapeHtml(cell)}</td>`
            )
            .join("") +
          "</tr>"
      )
      .join("");
  }

  function renderAccordions(site) {
    const wrap = document.getElementById("osAccordions");
    if (!wrap) return;
    const openStates = Array.from(wrap.querySelectorAll("details")).map((d) => d.open);
    const items = site.t("osAccordions") || [];
    const copyLabel = site.t("copyCmd") || "Copy";
    wrap.innerHTML = items
      .map((item, idx) => {
        const codeBlock = item.code
          ? `<div class="os-accordion-code">
              <pre id="osAccCode${idx}" class="code-block">${escapeHtml(item.code)}</pre>
              <button type="button" class="copy-mini" data-acc-copy="#osAccCode${idx}">${escapeHtml(copyLabel)}</button>
            </div>`
          : "";
        const linkBlock = item.linkHref
          ? `<p style="margin:12px 0 0;"><a class="oss-toggle-link" href="${escapeHtml(item.linkHref)}" target="_blank" rel="noopener">${escapeHtml(item.linkText || item.linkHref)}</a></p>`
          : "";
        return `
        <details class="faq-item"${idx === 0 || openStates[idx] ? " open" : ""}>
          <summary>
            <span>${escapeHtml(item.q)}</span>
            <span class="faq-plus" aria-hidden="true">+</span>
          </summary>
          <div class="faq-answer">
            <p style="margin:0;">${escapeHtml(item.body)}</p>
            ${codeBlock}
            ${linkBlock}
          </div>
        </details>`;
      })
      .join("");

    wrap.querySelectorAll("[data-acc-copy]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = document.querySelector(btn.dataset.accCopy);
        if (target) site.copyText(target.textContent.trim(), site.t("dlCopied"));
      });
    });
  }

  function initWorkFilm(site) {
    const box = document.getElementById("osWorkFilm");
    const poster = document.getElementById("osWorkPoster");
    const canvas = document.getElementById("osWorkCanvas");
    const ctrl = document.getElementById("osWorkToggle");
    if (!box || !poster || !canvas || !ctrl) return;

    const ctx = canvas.getContext("2d");
    let data = null;
    let sheet = null;
    let running = false;
    let elapsed = 0;
    let started = 0;
    let last = -1;
    let raf = 0;
    let loading = false;

    function syncBtn() {
      ctrl.textContent = running ? site.t("osWorkPause") : site.t("osWorkPlay");
      ctrl.setAttribute("aria-pressed", String(running));
    }

    function step() {
      if (!running || !data || !sheet) return;
      const t = (elapsed + (performance.now() - started)) % data.duration;
      const frames = data.frames;
      if (last < 0 || t < frames[last][0]) {
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(poster, 0, 0, canvas.width, canvas.height);
        last = 0;
      }
      while (last + 1 < frames.length && frames[last + 1][0] <= t) {
        const edits = frames[++last][1];
        for (const e of edits) {
          ctx.drawImage(sheet, e[1], e[2], e[3], e[4], e[5], e[6], e[3], e[4]);
        }
      }
      canvas.hidden = false;
      poster.hidden = true;
      raf = requestAnimationFrame(step);
    }

    async function ensureLoaded() {
      if (data && sheet) return true;
      if (loading) return false;
      loading = true;
      try {
        const [jsonRes, img] = await Promise.all([
          fetch("../assets/media/os-work-frames.json").then((r) => r.json()),
          new Promise((res, rej) => {
            const im = new Image();
            im.onload = () => res(im);
            im.onerror = rej;
            im.src = "../assets/media/os-work-sheet.webp";
          })
        ]);
        data = jsonRes;
        sheet = img;
        canvas.width = data.width;
        canvas.height = data.height;
        return true;
      } catch (_) {
        return false;
      } finally {
        loading = false;
      }
    }

    async function start() {
      const ok = await ensureLoaded();
      if (!ok) return;
      if (running) return;
      running = true;
      started = performance.now();
      syncBtn();
      raf = requestAnimationFrame(step);
    }

    function pause() {
      if (!running) return;
      elapsed = (elapsed + (performance.now() - started)) % (data ? data.duration : 11600);
      running = false;
      cancelAnimationFrame(raf);
      syncBtn();
    }

    ctrl.addEventListener("click", () => {
      if (running) pause();
      else start();
    });

    if ("IntersectionObserver" in window && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      const io = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (entry.isIntersecting) start();
            else pause();
          });
        },
        { threshold: 0.25 }
      );
      io.observe(box);
    }

    site.onLangChange(syncBtn);
    syncBtn();
  }

  function renderCommunity(site) {
    const showQr = site.getRegion() === "cn" || site.getLang() === "zh";
    const qrWrap = document.getElementById("osQrWrap");
    if (qrWrap) qrWrap.hidden = !showQr;
  }

  document.addEventListener("DOMContentLoaded", () => {
    const site = window.StarDiveSite;
    if (!site) return;

    const rerender = () => {
      renderPledges(site);
      renderTour(site);
      renderTableBody("osEditionBody", site.t("osEdRows"), 1);
      renderTableBody("osWorkBody", site.t("osWorkRows"), 0);
      renderTableBody("osPlatBody", site.t("osPlatRows"), 0);
      renderAccordions(site);
      renderCommunity(site);
    };

    site.onLangChange(rerender);
    rerender();
    initWorkFilm(site);
  });
})();
