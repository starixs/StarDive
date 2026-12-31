(function () {
  "use strict";

  const cfg = window.STARDIVE_CONFIG;
  const state = {
    qrTab: "wechat",
    ossOpen: false,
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

    const pill = document.getElementById("dlVersionPill");
    if (pill) {
      pill.textContent = `macOS v${state.mac.version} · Windows v${state.win.version}`;
    }

    const macBadge = document.getElementById("badgeRecMac");
    const winBadge = document.getElementById("badgeRecWin");
    const recMac = os !== "win";
    if (macBadge) macBadge.hidden = !recMac;
    if (winBadge) winBadge.hidden = recMac;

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

    const showQrDefault = site.getRegion() === "cn" || site.getLang() === "zh";
    const commTitle = document.getElementById("commCardTitle");
    const qrWrap = document.getElementById("qrCommunityWrap");
    const globalWrap = document.getElementById("globalCommunityWrap");
    if (commTitle) commTitle.textContent = showQrDefault ? site.t("trustCommTitleZh") : site.t("trustCommTitleEn");
    if (qrWrap) qrWrap.hidden = !showQrDefault;
    if (globalWrap) globalWrap.hidden = showQrDefault;

    const ossBtn = document.getElementById("toggleOssDrawer");
    if (ossBtn) {
      ossBtn.textContent = state.ossOpen ? site.t("ossDrawerHide") : site.t("ossDrawerToggle");
    }
  }

  function renderStepsList(id, items) {
    const el = document.getElementById(id);
    if (!el || !Array.isArray(items)) return;
    el.innerHTML = items.map((txt) => `<li>${escapeHtml(txt)}</li>`).join("");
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

  function toggleOssDrawer(site, forceOpen) {
    state.ossOpen = typeof forceOpen === "boolean" ? forceOpen : !state.ossOpen;
    const drawer = document.getElementById("ossDrawer");
    const btn = document.getElementById("toggleOssDrawer");
    if (drawer) drawer.hidden = !state.ossOpen;
    if (btn) {
      btn.setAttribute("aria-expanded", String(state.ossOpen));
      btn.textContent = state.ossOpen ? site.t("ossDrawerHide") : site.t("ossDrawerToggle");
    }
    if (state.ossOpen && drawer) {
      drawer.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  function fetchLiveManifests(site) {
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
            if (typeof dmg.digest === "string" && /^sha256:[0-9a-f]{64}$/i.test(dmg.digest)) {
              state.mac.sha256 = dmg.digest.slice(7).toLowerCase();
            }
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
            if (typeof exe.digest === "string" && /^sha256:[0-9a-f]{64}$/i.test(exe.digest)) {
              state.win.sha256 = exe.digest.slice(7).toLowerCase();
            }
          }
        }
        renderReleaseCards(site);
      })
      .catch(() => {});
  }

  document.addEventListener("DOMContentLoaded", () => {
    const site = window.StarDiveSite;
    if (!site) return;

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

    const ossBtn = document.getElementById("toggleOssDrawer");
    if (ossBtn) {
      ossBtn.addEventListener("click", () => toggleOssDrawer(site));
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
      toggleOssDrawer(site, true);
    }

    site.onLangChange(() => renderReleaseCards(site));
    renderReleaseCards(site);
    fetchLiveManifests(site);
  });
})();
