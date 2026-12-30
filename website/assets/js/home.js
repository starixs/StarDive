(function () {
  "use strict";

  const cfg = window.STARDIVE_CONFIG;
  const chapters = cfg.chapters;
  let activeStep = 0;

  function fmtTime(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${m}:${String(rem).padStart(2, "0")}`;
  }

  function renderSteps(site) {
    const rail = document.getElementById("stepsRail");
    if (!rail) return;
    const steps = site.t("steps") || [];
    rail.innerHTML = steps
      .map(
        (step, i) => `
      <button type="button" class="step-item${i === activeStep ? " active" : ""}" data-step-index="${i}" aria-pressed="${i === activeStep}">
        <span class="step-num">${i + 1}</span>
        <span class="step-body">
          <strong>${escapeHtml(step.title)}</strong>
          <span>${escapeHtml(step.desc)}</span>
        </span>
        <span class="step-ts">${fmtTime(chapters[i] || 0)}</span>
      </button>`
      )
      .join("");

    rail.querySelectorAll("[data-step-index]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.stepIndex);
        jumpToChapter(idx, site);
      });
    });
    updateWorkflowBar(site);
  }

  function updateWorkflowBar(site) {
    const steps = site.t("steps") || [];
    const labelEl = document.getElementById("wfCurrentStep");
    const timeEl = document.getElementById("wfCurrentTime");
    const step = steps[activeStep];
    if (labelEl && step) {
      const prefix = site.getLang() === "zh" ? `第 ${activeStep + 1} 步 · ` : `Step ${activeStep + 1} · `;
      labelEl.textContent = prefix + step.title;
    }
    if (timeEl) {
      const video = document.getElementById("workflowVideo");
      const cur = video && video.currentTime > 0 ? video.currentTime : chapters[activeStep] || 0;
      const dur = video && Number.isFinite(video.duration) && video.duration > 0 ? video.duration : 38;
      timeEl.textContent = `${fmtTime(cur)} / ${fmtTime(dur)}`;
    }
  }

  function setActiveStep(idx, site) {
    if (idx === activeStep) return;
    activeStep = idx;
    document.querySelectorAll("#stepsRail .step-item").forEach((el, i) => {
      const isAct = i === idx;
      el.classList.toggle("active", isAct);
      el.setAttribute("aria-pressed", String(isAct));
    });
    updateWorkflowBar(site);
  }

  function jumpToChapter(idx, site) {
    const video = document.getElementById("workflowVideo");
    const overlay = document.getElementById("wfPlayOverlay");
    setActiveStep(idx, site);
    if (!video) return;
    const target = chapters[idx] ?? 0;
    const seekAndPlay = () => {
      try {
        video.currentTime = target;
      } catch (_) {}
      video.play().catch(() => {});
      if (overlay) overlay.classList.add("hidden");
    };
    if (video.readyState >= 1) {
      seekAndPlay();
    } else {
      video.addEventListener("loadedmetadata", seekAndPlay, { once: true });
      video.load();
    }
  }

  function renderComparison(site) {
    const tbody = document.getElementById("compareBody");
    if (!tbody) return;
    const rows = site.t("cmpRows") || [];
    tbody.innerHTML = rows
      .map(
        (r) => `
      <tr>
        <td>${escapeHtml(r[0])}</td>
        <td class="col-stardive"><strong>${escapeHtml(r[1])}</strong></td>
        <td>${escapeHtml(r[2])}</td>
        <td>${escapeHtml(r[3])}</td>
      </tr>`
      )
      .join("");
  }

  function renderFaqs(site) {
    const container = document.getElementById("faqGrid");
    if (!container) return;
    const openStates = Array.from(container.querySelectorAll("details")).map((d) => d.open);
    const faqs = site.t("faqs") || [];
    container.innerHTML = faqs
      .map(
        (item, idx) => `
      <details class="faq-item"${openStates[idx] ? " open" : ""}>
        <summary>
          <span>${escapeHtml(item.q)}</span>
          <span class="faq-plus" aria-hidden="true">+</span>
        </summary>
        <div class="faq-answer">${escapeHtml(item.a)}</div>
      </details>`
      )
      .join("");
  }

  function updateHeroCta(site, os) {
    const btn = document.getElementById("heroPrimaryCta");
    if (!btn) return;
    if (os === "mac") btn.textContent = site.t("heroPrimaryMac");
    else if (os === "win") btn.textContent = site.t("heroPrimaryWin");
    else btn.textContent = site.t("heroPrimaryDefault");
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function bindVideoOverlay(videoId, overlayId) {
    const video = document.getElementById(videoId);
    const overlay = document.getElementById(overlayId);
    if (!video || !overlay) return;
    overlay.addEventListener("click", () => {
      overlay.classList.add("hidden");
      video.play().catch(() => {});
    });
    video.addEventListener("play", () => overlay.classList.add("hidden"));
    video.addEventListener("ended", () => overlay.classList.remove("hidden"));
  }

  document.addEventListener("DOMContentLoaded", () => {
    const site = window.StarDiveSite;
    if (!site) return;

    bindVideoOverlay("heroVideo", "heroPlayOverlay");
    bindVideoOverlay("workflowVideo", "wfPlayOverlay");

    const wfVideo = document.getElementById("workflowVideo");
    if (wfVideo) {
      wfVideo.addEventListener("timeupdate", () => {
        const cur = wfVideo.currentTime;
        let idx = 0;
        for (let i = 0; i < chapters.length; i++) {
          if (cur + 0.15 >= chapters[i]) idx = i;
        }
        setActiveStep(idx, site);
        updateWorkflowBar(site);
      });
    }

    const rerender = (_lang, _region, os) => {
      updateHeroCta(site, os);
      renderSteps(site);
      renderComparison(site);
      renderFaqs(site);
    };

    site.onLangChange(rerender);
    rerender(site.getLang(), site.getRegion(), site.getOS());
  });
})();
