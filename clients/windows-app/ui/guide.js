// 1:1 port of FreefallCore/QuickGuide.swift + FreefallApp/QuickGuideView.swift.
// Shared between Onboarding Step 3 and the standalone Quick Guide modal so
// habits, dynamic shortcuts, auto-pause timing, and safety notes never drift.
(() => {
  "use strict";

  const KEY_NAMES = {
    Space: "Space", Enter: "Enter", Tab: "Tab", Backspace: "Backspace", Delete: "Delete",
    Home: "Home", End: "End", PageUp: "PageUp", PageDown: "PageDown",
    Up: "↑", Down: "↓", Left: "←", Right: "→",
    Backquote: "`", Minus: "-", Equal: "=", BracketLeft: "[", BracketRight: "]",
    Backslash: "\\", Semicolon: ";", Quote: "'", Comma: ",", Period: ".", Slash: "/"
  };

  function formatShortcut(spec, en) {
    if (!spec || typeof spec !== "string" || !spec.trim()) return "";
    return spec.trim().split("+").map(part => {
      if (part === "LeftShift") return en ? "Left Shift" : "左 Shift";
      return KEY_NAMES[part] || part;
    }).join(" + ");
  }

  function build(input = {}) {
    const lang = input.lang
      ? (input.lang === "en" ? "en" : "zh-Hans")
      : (globalThis.StarDiveI18n?.resolveLang?.(input.uiLanguage || "system") || "zh-Hans");
    const en = lang === "en";
    const t = (zh, enText) => (en ? enText : zh);

    const usesPushToTalk = Boolean(input.usesPushToTalk);
    const supportsLiveVoice = input.supportsLiveVoice !== false;
    const confirmRisky = input.confirmRisky !== false;
    const idlePauseMinutes = Number.isFinite(Number(input.idlePauseMinutes)) ? Number(input.idlePauseMinutes) : 5;
    const voiceSpec = String(input.voiceToggle || "").trim();
    const taskSpec = String(input.taskToggle || "").trim();
    const openSpec = String(input.open || "Ctrl+Shift+Space").trim();
    const voiceDisplay = formatShortcut(voiceSpec, en);
    const taskDisplay = formatShortcut(taskSpec, en);
    const openDisplay = formatShortcut(openSpec, en);

    const autoPauseZh = idlePauseMinutes > 0
      ? `（静默 ${idlePauseMinutes} 分钟后才自动暂停）`
      : "（当前已关闭静默自动暂停）";
    const autoPauseEn = idlePauseMinutes > 0
      ? ` (auto-pauses after ${idlePauseMinutes} min of silence)`
      : " (auto-pause on silence is off)";

    let habits;
    let shortcuts;
    let shortcutsWarning = null;
    let findTipText;

    if (usesPushToTalk) {
      const talkDisplay = voiceDisplay || (en ? "Click mic" : "点小岛麦克风");
      const sharedWarning = (input.voiceShortcutNote && input.voiceShortcutNote === input.openShortcutNote)
        ? input.voiceShortcutNote : null;
      shortcutsWarning = sharedWarning;
      const muteDetail = supportsLiveVoice
        ? t(
          `开启连续语音后会持续收音，不点静音就会一直开着${autoPauseZh}。不说话或离开电脑前，请点小岛静音或连按两次 Esc 关闭收音。`,
          `In live voice, the mic stays on until muted${autoPauseEn}. Mute on the island or press Esc twice before stepping away.`
        )
        : t(
          `单次语音只在点击或触发 ${talkDisplay} 录音期间收音；若后续开启连续语音，不说话或离开电脑前请记得及时静音。`,
          `Single voice listens only while recording (${talkDisplay}). If you turn on live voice later, mute before stepping away.`
        );
      habits = [
        {
          id: "mute-habit",
          symbol: "mic-off",
          badge: t("必知", "Important"),
          title: t("不说话或离开，记得及时静音", "Mute when done or away"),
          detail: muteDetail
        },
        {
          id: "mouse-habit",
          symbol: "hand",
          badge: t("防中断", "Hands off"),
          title: t("执行任务时，先别碰鼠标", "Hands off the mouse while running"),
          detail: t(
            "前台操作电脑时，移动鼠标或敲键盘会立刻触发安全接管，导致当前任务中断停止。等待完成即可；想中途接手，动鼠标或连按两次 Esc。",
            "In Drive mode, moving the mouse or typing immediately interrupts the task and hands control back. Wait to finish, or move to take over."
          )
        }
      ];
      shortcuts = [
        {
          id: "talk",
          keycaps: [voiceDisplay || t("未设置", "Not set")],
          title: t("语音输入", "Voice input"),
          detail: t("按一次开始说话，再按一次结束并自动识别执行。", "Press once to speak, then press again to transcribe and run."),
          warning: sharedWarning ? null : (input.voiceShortcutNote || null),
          emphasized: Boolean(voiceDisplay)
        },
        {
          id: "open",
          keycaps: [openDisplay || t("未设置", "Not set")],
          title: t("打开指令框", "Open command box"),
          detail: t("在任意应用上唤起灵动岛，可直接打字或查看状态。", "Summon the island from any app to type or check status."),
          warning: sharedWarning ? null : (input.openShortcutNote || null),
          emphasized: false
        },
        {
          id: "emergency-stop",
          keycaps: ["Esc", "Esc"],
          title: t("紧急停止", "Emergency stop"),
          detail: t("连按两次 Esc，立即停止当前任务并关闭收音。", "Press Esc twice anytime to stop the task and listening."),
          warning: null,
          emphasized: false
        }
      ];
      const wakeZh = openDisplay ? `按 ${openDisplay} 或点托盘图标` : "点任务栏托盘 StarDive 图标";
      const wakeEn = openDisplay ? `press ${openDisplay} or click the tray icon` : "click the StarDive tray icon";
      findTipText = t(
        `平时小岛会自动收起不挡视线，随时${wakeZh}唤起，拖动可调整位置。`,
        `The island hides when idle—${wakeEn} anytime, or drag to move.`
      );
    } else {
      const sharedWarning = (input.voiceShortcutNote && input.voiceShortcutNote === input.taskShortcutNote)
        ? input.voiceShortcutNote : null;
      shortcutsWarning = sharedWarning;
      const muteActionZh = voiceDisplay ? `点小岛静音或按 ${voiceDisplay}` : "点小岛右侧麦克风图标静音";
      const muteActionEn = voiceDisplay ? `mute on the island or press ${voiceDisplay}` : "click the island mic button";
      const stopActionZh = taskDisplay ? `直接动鼠标或按 ${taskDisplay} 停止。` : "直接动鼠标即可立刻接手。";
      const stopActionEn = taskDisplay ? `move the mouse or press ${taskDisplay}.` : "move the mouse anytime.";
      const usesLeftShift = voiceSpec.startsWith("LeftShift+") || taskSpec.startsWith("LeftShift+");
      const taskDetail = usesLeftShift
        ? t(
          "立刻终止正在执行的操作，不改变麦克风开麦或静音状态（右 Shift 正常输入大写）。",
          "Stops the active task without changing mic mute state. Right Shift still types capitals."
        )
        : t(
          "立刻终止正在执行的操作，不改变麦克风开麦或静音状态。",
          "Stops the active task without changing mic mute state."
        );
      habits = [
        {
          id: "mute-habit",
          symbol: "mic-off",
          badge: t("必知", "Important"),
          title: t("不说话或离开，记得及时静音", "Mute when done or away"),
          detail: t(
            `开麦后会持续收音，不点静音就会一直开着${autoPauseZh}。不说话或离开电脑前，请${muteActionZh}；静音不会打断正在执行的任务。`,
            `The mic stays open until you mute it${autoPauseEn}. Before stepping away or chatting, ${muteActionEn}—muting won't stop a running task.`
          )
        },
        {
          id: "mouse-habit",
          symbol: "hand",
          badge: t("防中断", "Hands off"),
          title: t("执行任务时，先别碰鼠标", "Hands off the mouse while running"),
          detail: t(
            `前台操作电脑时，移动鼠标或敲键盘会立刻触发安全接管，导致当前任务中断停止。等待完成即可；想自己接手，${stopActionZh}`,
            `In Drive mode, moving the mouse or typing immediately interrupts the task and hands control back. Wait to finish, or ${stopActionEn}`
          )
        }
      ];
      shortcuts = [
        {
          id: "voice-toggle",
          keycaps: [voiceDisplay || t("未设置", "Not set")],
          title: t("唤醒小岛 / 开麦与静音", "Wake island / Mute & unmute"),
          detail: t(
            "待命按一次唤起开麦；收音中按一次只关麦（不中断任务），也可点小岛右侧麦克风图标。",
            "Wake and open the mic, or press again to mute without stopping a task."
          ),
          warning: sharedWarning ? null : (input.voiceShortcutNote || null),
          emphasized: Boolean(voiceDisplay)
        },
        {
          id: "task-toggle",
          keycaps: [taskDisplay || t("未设置", "Not set")],
          title: t("仅停止当前任务", "Stop current task only"),
          detail: taskDetail,
          warning: sharedWarning ? null : (input.taskShortcutNote || null),
          emphasized: false
        },
        {
          id: "end-turn",
          keycaps: ["Esc", "Esc"],
          title: t("结束本轮（停任务并关麦）", "End turn (stop task & mute)"),
          detail: t(
            "连按两次 Esc，同时停止当前任务并关闭麦克风；任何时候都能一键兜底。",
            "Press Esc twice anytime to stop the active task and mute the mic together."
          ),
          warning: null,
          emphasized: false
        }
      ];
      const wakeZh = voiceDisplay ? `按 ${voiceDisplay} 或点托盘图标` : "点任务栏托盘 StarDive 图标";
      const wakeEn = voiceDisplay ? `press ${voiceDisplay} or click the tray icon` : "click the StarDive tray icon";
      findTipText = t(
        `静音后小岛 6 秒自动收起不挡视线，随时${wakeZh}唤起，拖动可调整位置。`,
        `After muting, the island hides in 6s—${wakeEn} anytime, or drag to move.`
      );
    }

    const confirmTipText = confirmRisky
      ? t(
        "涉及付款、删除等敏感操作前，StarDive 会在右上角先向你确认，口头回答后才执行。",
        "Before spending money or deleting files, StarDive asks in the top-right card for spoken confirmation."
      )
      : t(
        "当前已关闭敏感操作确认；可在「设置 → 安全」中重新开启付款、删除前确认。",
        "Sensitive-action confirmation is currently off; re-enable it anytime in Settings > Safety."
      );

    return {
      lang,
      heading: t("常用快捷键", "Essential shortcuts"),
      habits,
      shortcuts,
      shortcutsWarning,
      tips: [
        { id: "island-find", symbol: "dock", text: findTipText },
        { id: "confirm-safe", symbol: "shield", text: confirmTipText }
      ]
    };
  }

  const ICONS = {
    "mic-off": "M2 2l20 20M9 5a3 3 0 0 1 6 0v7M5 11a7 7 0 0 0 12 5M12 18v4m-4 0h8",
    hand: "M18 11V6a2 2 0 0 0-4 0v4M14 10V4a2 2 0 0 0-4 0v6M10 10V6a2 2 0 0 0-4 0v8l-1.5-1.5a2 2 0 0 0-2.8 2.8L7 21h9a4 4 0 0 0 4-4v-5a2 2 0 0 0-2-2z",
    dock: "M3 4h18v16H3zM3 9h18",
    shield: "M12 2l8 3v6q0 7-8 11-8-4-8-11V5Z M9 12l2 2 4-4",
    warn: "M12 3L2 20h20L12 3zM12 9v5m0 3v.1"
  };

  function iconSvg(name) {
    const path = ICONS[name] || ICONS.shield;
    return `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`;
  }

  function render(container, input) {
    if (!container) return null;
    const snap = build(input);
    const doc = container.ownerDocument || document;
    const el = (tag, cls, text) => {
      const node = doc.createElement(tag);
      if (cls) node.className = cls;
      if (text != null) node.textContent = text;
      return node;
    };

    const wrap = el("div", "guideStack");

    // 1. Two side-by-side habit cards.
    const habitsGrid = el("div", "guideHabits");
    for (const h of snap.habits) {
      const card = el("div", "guideHabitCard");
      const head = el("div", "guideHabitHead");
      const box = el("span", "guideIconBox");
      box.innerHTML = iconSvg(h.symbol);
      const badge = el("span", "guideBadge", h.badge);
      head.append(box, badge);
      card.append(head, el("strong", "guideHabitTitle", h.title), el("p", "guideHabitDetail", h.detail));
      habitsGrid.append(card);
    }
    wrap.append(habitsGrid);

    // 2. Essential shortcuts card.
    const scSection = el("div", "guideSection");
    scSection.append(el("div", "guideSectionTitle", snap.heading));
    const scCard = el("div", "guideShortcutsCard");
    snap.shortcuts.forEach((row) => {
      const r = el("div", "guideShortcutRow");
      const meta = el("div", "guideShortcutMeta");
      meta.append(el("strong", null, row.title), el("p", null, row.detail));
      if (row.warning) meta.append(el("small", "guideWarn", row.warning));
      const caps = el("div", "guideKeycaps");
      for (const cap of row.keycaps) {
        caps.append(el("kbd", "guideKeycap" + (row.emphasized ? " lit" : ""), cap));
      }
      r.append(meta, caps);
      scCard.append(r);
    });
    if (snap.shortcutsWarning) {
      const warnRow = el("div", "guideSharedWarn");
      warnRow.innerHTML = iconSvg("warn");
      warnRow.append(el("span", null, snap.shortcutsWarning));
      scCard.append(warnRow);
    }
    scSection.append(scCard);
    wrap.append(scSection);

    // 3. Everyday tips card.
    const tipsCard = el("div", "guideTipsCard");
    for (const tip of snap.tips) {
      const row = el("div", "guideTipRow");
      const ico = el("span", "guideTipIcon");
      ico.innerHTML = iconSvg(tip.symbol);
      row.append(ico, el("span", "guideTipText", tip.text));
      tipsCard.append(row);
    }
    wrap.append(tipsCard);

    container.replaceChildren(wrap);
    return snap;
  }

  globalThis.StarDiveGuide = { build, render, formatShortcut };
})();
