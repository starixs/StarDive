(function () {
  "use strict";

  const cfg = window.STARDIVE_CONFIG;
  const state = {
    edition: "official",
    qrTab: "wechat",
    mac: Object.assign({}, cfg.defaults.mac),
    win: Object.assign({}, cfg.defaults.win)
  };

  function formatMB(bytes) {
    if (!bytes || !Number.isFinite(bytes)) return "";
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function formatDate(iso) {
    if (!iso) return "";
    return String(iso).slice(0, 10);
  }

  function renderReleaseCards(site) {
    const isCnPrimary = site.getRegion() === "cn" || site.getLang() === "zh";
    const os = site.getOS();

    // Version pill
    const pill = document.getElementById("dlVersionPill");
    if (pill) {
      pill.textContent = `macOS v${state.mac.version} · Windows v${state.win.version}`;
    }

    // OS recommendation highlight
    const macCard = document.getElementById("cardMac");
    const winCard = document.getElementById("cardWin");
    const macBadge = document.getElementById("badgeRecMac");
    const winBadge = document.getElementById("badgeRecWin");
    if (macCard && winCard) {
      const recMac = os !== "win";
      macCard.classList.toggle("recommended", recMac);
      winCard.classList.toggle("recommended", !recMac);
      if (macBadge) macBadge.hidden = !recMac;
      if (winBadge) winBadge.hidden = recMac;
    }

    // macOS card fields
    setText("macSize", formatMB(state.mac.sizeBytes));
    setText("macReleaseMeta", `v${state.mac.version} · ${site.t("dlReleasedPrefix")} ${formatDate(state.mac.published)}`);
    setText("macShaVal", state.mac.sha256);
    const macBtn = document.getElementById("macDownloadBtn");
    const macAlt = document.getElementById("macAltLink");
    if (macBtn) {
      macBtn.href = isCnPrimary ? state.mac.ossUrl : state.mac.githubUrl;
      macBtn.querySelector("span").textContent = isCnPrimary ? site.t("dlMacBtnCn") : site.t("dlMacBtnGlobal");
    }
    if (macAlt) {
      macAlt.href = isCnPrimary ? state.mac.githubUrl : state.mac.ossUrl;
      macAlt.textContent = isCnPrimary ? site.t("dlMacAltCn") : site.t("dlMacAltGlobal");
    }
    renderStepsList("macSteps", site.t("dlMacSteps"));

    // Windows card fields
    setText("winSize", formatMB(state.win.sizeBytes));
    setText("winReleaseMeta", `v${state.win.version} · ${site.t("dlReleasedPrefix")} ${formatDate(state.win.published)}`);
    setText("winShaVal", state.win.sha256);
    const winBtn = document.getElementById("winDownloadBtn");
    const winAlt = document.getElementById("winAltLink");
    if (winBtn) {
      winBtn.href = isCnPrimary ? state.win.ossUrl : state.win.githubUrl;
      winBtn.querySelector("span").textContent = isCnPrimary ? site.t("dlWinBtnCn") : site.t("dlWinBtnGlobal");
    }
    if (winAlt) {
      winAlt.href = isCnPrimary ? state.win.githubUrl : state.win.ossUrl;
      winAlt.textContent = isCnPrimary ? site.t("dlWinAltCn") : site.t("dlWinAltGlobal");
    }
    renderStepsList("winSteps", site.t("dlWinSteps"));

    // Community card adapts to CN vs Global
    const showQrDefault = site.getRegion() === "cn" || site.getLang() === "zh";
    const commTitle = document.getElementById("commCardTitle");
    const commDesc = document.getElementById("commCardDesc");
    const qrWrap = document.getElementById("qrCommunityWrap");
    const globalWrap = document.getElementById("globalCommunityWrap");
    if (commTitle) commTitle.textContent = showQrDefault ? site.t("trustCommTitleZh") : site.t("trustCommTitleEn");
    if (commDesc) commDesc.textContent = showQrDefault ? site.t("trustCommDescZh") : site.t("trustCommDescEn");
    if (qrWrap) qrWrap.hidden = !showQrDefault;
    if (globalWrap) globalWrap.hidden = showQrDefault;
  }

  function renderStepsList(id, items) {
    const el = document.getElementById(id);
    if (!el || !Array.isArray(items)) return;
    el.innerHTML = items
      .map(
        (txt, i) =>
          `<li><span class="step-idx">${i + 1}</span><span>${escapeHtml(txt)}</span></li>`
      )
      .join("");
  }

  function setText(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  }

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function switchEdition(ed) {
    state.edition = ed;
    const officialSec = document.getElementById("panelOfficial");
    const ossSec = document.getElementById("panelOss");
    document.querySelectorAll("[data-edition-tab]").forEach((btn) => {
      const selected = btn.dataset.editionTab === ed;
      btn.setAttribute("aria-selected", String(selected));
    });
    if (officialSec) officialSec.hidden = ed !== "official";
    if (ossSec) ossSec.hidden = ed !== "oss";
  }

  function switchQr(kind) {
    state.qrTab = kind;
    const img = document.getElementById("qrImage");
    if (img) {
      img.src = kind === "qq" ? "../assets/img/qr-qq.png" : "../assets/img/qr-wechat.png";
      img.alt = kind === "qq" ? "StarDive QQ Community QR Code" : "StarDive WeChat Feedback Group QR Code";
    }
    document.querySelectorAll("[data-qr-tab]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.qrTab === kind);
    });
  }

  function fetchLiveManifests(site) {
    // Refresh version, release date, file size, and GitHub download URLs via CORS-enabled GitHub Releases API
    fetch(`https://api.github.com/repos/${cfg.repo}/releases?per_page=8`, {
      headers: { Accept: "application/vnd.github+json" }
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((releases) => {
        if (!Array.isArray(releases)) return;
        const macRel = releases.find((r) => !r.draft && /^v\d+\.\d+/.test(r.tag_name || ""));
        if (macRel) {
          const dmg = (macRel.assets || []).find((a) => a.name === state.mac.name);
          if (dmg) {
            state.mac.version = (macRel.tag_name || "").replace(/^v/, "") || state.mac.version;
            state.mac.tag = macRel.tag_name;
            state.mac.published = macRel.published_at || state.mac.published;
            if (dmg.size) state.mac.sizeBytes = dmg.size;
            if (dmg.browser_download_url) state.mac.githubUrl = dmg.browser_download_url;
          }
        }
        const winRel = releases.find((r) => !r.draft && /^vwindows-\d+\.\d+/.test(r.tag_name || ""));
        if (winRel) {
          const exe = (winRel.assets || []).find((a) => a.name === state.win.name);
          if (exe) {
            state.win.version = (winRel.tag_name || "").replace(/^vwindows-/, "") || state.win.version;
            state.win.tag = winRel.tag_name;
            state.win.published = winRel.published_at || state.win.published;
            if (exe.size) state.win.sizeBytes = exe.size;
            if (exe.browser_download_url) state.win.githubUrl = exe.browser_download_url;
          }
        }
        renderReleaseCards(site);
      })
      .catch(() => {});
  }

  document.addEventListener("DOMContentLoaded", () => {
    const site = window.StarDiveSite;
    if (!site) return;

    document.querySelectorAll("[data-edition-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchEdition(btn.dataset.editionTab));
    });

    document.querySelectorAll("[data-qr-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchQr(btn.dataset.qrTab));
    });

    const shareBtn = document.getElementById("shareDownloadBtn");
    if (shareBtn) {
      shareBtn.addEventListener("click", () => {
        site.copyText(window.location.href, site.t("dlShareCopied"));
      });
    }

    const macShaBtn = document.getElementById("copyMacSha");
    if (macShaBtn) {
      macShaBtn.addEventListener("click", () => site.copyText(state.mac.sha256, site.t("dlCopied")));
    }
    const winShaBtn = document.getElementById("copyWinSha");
    if (winShaBtn) {
      winShaBtn.addEventListener("click", () => site.copyText(state.win.sha256, site.t("dlCopied")));
    }

    const showQrBtn = document.getElementById("toggleQrGlobal");
    if (showQrBtn) {
      showQrBtn.addEventListener("click", () => {
        const qrWrap = document.getElementById("qrCommunityWrap");
        if (qrWrap) qrWrap.hidden = !qrWrap.hidden;
      });
    }

    const params = new URLSearchParams(window.location.search);
    if (params.get("edition") === "oss" || window.location.hash === "#oss") {
      switchEdition("oss");
    }

    site.onLangChange(() => renderReleaseCards(site));
    renderReleaseCards(site);
    fetchLiveManifests(site);
  });
})();
