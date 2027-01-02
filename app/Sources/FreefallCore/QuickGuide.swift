import Foundation

/// Pure data and localized copy for the macOS Quick Guide, shared between
/// Onboarding Step 3 and the standalone "Quick Guide" window so shortcuts,
/// auto-pause timing, safety settings, and mode-specific habits never drift.
public enum QuickGuide {
    public struct Input: Equatable, Sendable {
        public var usesPushToTalk: Bool
        public var voiceToggle: Shortcut?
        public var taskToggle: Shortcut?
        public var talk: Shortcut
        public var open: Shortcut?
        public var idlePauseMinutes: Int
        public var voiceShortcutNote: String?
        public var taskShortcutNote: String?
        public var openShortcutNote: String?
        public var talkShortcutNote: String?
        public var confirmRisky: Bool
        public var directRealtimeActions: Bool
        public var supportsLiveVoice: Bool

        public init(
            usesPushToTalk: Bool,
            voiceToggle: Shortcut?,
            taskToggle: Shortcut?,
            talk: Shortcut,
            open: Shortcut?,
            idlePauseMinutes: Int,
            voiceShortcutNote: String?,
            taskShortcutNote: String?,
            openShortcutNote: String?,
            talkShortcutNote: String? = nil,
            confirmRisky: Bool = true,
            directRealtimeActions: Bool = false,
            supportsLiveVoice: Bool = true
        ) {
            self.usesPushToTalk = usesPushToTalk
            self.voiceToggle = voiceToggle
            self.taskToggle = taskToggle
            self.talk = talk
            self.open = open
            self.idlePauseMinutes = idlePauseMinutes
            self.voiceShortcutNote = voiceShortcutNote
            self.taskShortcutNote = taskShortcutNote
            self.openShortcutNote = openShortcutNote
            self.talkShortcutNote = talkShortcutNote
            self.confirmRisky = confirmRisky
            self.directRealtimeActions = directRealtimeActions
            self.supportsLiveVoice = supportsLiveVoice
        }
    }

    public struct Habit: Identifiable, Equatable, Sendable {
        public let id: String
        public let symbol: String
        public let badge: String
        public let title: String
        public let detail: String
        public let spokenDetail: String

        public init(id: String, symbol: String, badge: String, title: String, detail: String, spokenDetail: String? = nil) {
            self.id = id
            self.symbol = symbol
            self.badge = badge
            self.title = title
            self.detail = detail
            self.spokenDetail = spokenDetail ?? detail
        }
    }

    public struct ShortcutRow: Identifiable, Equatable, Sendable {
        public let id: String
        public let keycaps: [String]
        public let spokenShortcut: String
        public let title: String
        public let detail: String
        public let warning: String?
        public let emphasized: Bool

        public init(
            id: String,
            keycaps: [String],
            spokenShortcut: String,
            title: String,
            detail: String,
            warning: String? = nil,
            emphasized: Bool = false
        ) {
            self.id = id
            self.keycaps = keycaps
            self.spokenShortcut = spokenShortcut
            self.title = title
            self.detail = detail
            self.warning = warning
            self.emphasized = emphasized
        }
    }

    public struct Tip: Identifiable, Equatable, Sendable {
        public let id: String
        public let symbol: String
        public let text: String
        public let spokenText: String

        public init(id: String, symbol: String, text: String, spokenText: String? = nil) {
            self.id = id
            self.symbol = symbol
            self.text = text
            self.spokenText = spokenText ?? text
        }
    }

    public struct Snapshot: Equatable, Sendable {
        public let habits: [Habit]
        public let shortcuts: [ShortcutRow]
        public let shortcutsWarning: String?
        public let tips: [Tip]

        public init(habits: [Habit], shortcuts: [ShortcutRow], shortcutsWarning: String? = nil, tips: [Tip]) {
            self.habits = habits
            self.shortcuts = shortcuts
            self.shortcutsWarning = shortcutsWarning
            self.tips = tips
        }
    }

    /// Spoken VoiceOver description of a shortcut without raw modifier symbols.
    public static func spoken(_ shortcut: Shortcut?) -> String {
        guard let shortcut else { return tr("未设置", "not set") }
        guard SeedLanguage.chinese else { return shortcut.words }
        let mods = shortcut.modifiers.sorted().map { m -> String in
            switch m {
            case .control: return "Control"
            case .option: return "Option"
            case .shift: return "Shift"
            case .leftShift: return "左 Shift"
            case .cmd: return "Command"
            }
        }
        return (mods + [Shortcut.keyName(shortcut.keyCode)]).joined(separator: " 加 ")
    }

    /// Replaces visual shortcut glyph strings with VoiceOver-friendly words.
    private static func spokenCopy(_ text: String, shortcuts: [Shortcut?]) -> String {
        var result = text
        for s in shortcuts.compactMap({ $0 }) {
            result = result.replacingOccurrences(of: s.display, with: spoken(s))
        }
        return result
    }

    public static func build(_ input: Input) -> Snapshot {
        let activeShortcuts: [Shortcut?] = [input.voiceToggle, input.taskToggle, input.talk, input.open]
            // Expand ⇧⌘K before ⌘K so an overlapping shortcut cannot leave a raw modifier.
            .sorted { ($0?.display.count ?? 0) > ($1?.display.count ?? 0) }
        let autoPauseZh = input.idlePauseMinutes > 0
            ? "（静默 \(input.idlePauseMinutes) 分钟后才自动暂停）"
            : "（当前已关闭静默自动暂停）"
        let autoPauseEn = input.idlePauseMinutes > 0
            ? " (auto-pauses after \(input.idlePauseMinutes) min of silence)"
            : " (auto-pause on silence is off)"

        let endTurnDetail = input.supportsLiveVoice
            ? tr(
                "无响应时右键点按菜单栏中的 StarDive，选「停止任务」，另选「静音麦克风」。",
                "For Stop Task or Mute microphone, right-click StarDive in the menu bar."
            )
            : tr(
                "停止任务和收音。无响应时右键点按菜单栏中的 StarDive，选「停止任务」。",
                "Stop and mute. For Stop Task only, right-click StarDive in the menu bar."
            )

        let habits: [Habit]
        let shortcuts: [ShortcutRow]
        let shortcutsWarning: String?
        let findTipText: String

        // Keep the configured keys in the list, but suggest only registered shortcuts.
        if input.usesPushToTalk {
            let openDisplay = input.openShortcutNote == nil ? input.open?.display : nil
            let sharedWarning: String? =
                (input.talkShortcutNote != nil && input.talkShortcutNote == input.openShortcutNote)
                ? input.talkShortcutNote : nil
            shortcutsWarning = sharedWarning

            let muteDetail: String = input.supportsLiveVoice
                ? tr(
                    "开启连续语音后会持续收音，不点静音就会一直开着\(autoPauseZh)。不说话或离开电脑前，请点小岛静音或连按两次 Esc 关闭收音。",
                    "In live voice, the mic stays on until muted\(autoPauseEn). Mute on the island or press Esc twice before stepping away."
                )
                : tr(
                    "按住说话只在按住 \(input.talk.display) 时收音，松开即停；若后续开启连续语音，不说话或离开电脑前请记得及时静音。",
                    "Push to talk listens only while you hold \(input.talk.display). If you turn on live voice later, mute before stepping away."
                )

            habits = [
                Habit(
                    id: "mute-habit",
                    symbol: "mic.slash.fill",
                    badge: tr("必知", "Important"),
                    title: tr("不说话或离开，记得及时静音", "Mute when done or away"),
                    detail: muteDetail
                ),
                Habit(
                    id: "mouse-habit",
                    symbol: "hand.raised.fill",
                    badge: tr("防中断", "Hands off"),
                    title: tr("执行任务时，先别碰鼠标", "Hands off the mouse while running"),
                    detail: tr(
                        "前台操作电脑时，移动鼠标或敲键盘会立刻触发安全接管，导致当前任务中断停止。等待完成即可；想中途接手，动鼠标或连按两次 Esc。",
                        "In Drive mode, moving the mouse or typing immediately interrupts the task and hands control back. Wait to finish, or move to take over."
                    )
                ),
            ]
            shortcuts = [
                ShortcutRow(
                    id: "talk",
                    keycaps: [input.talk.display],
                    spokenShortcut: spoken(input.talk),
                    title: tr("按住说话", "Push to talk"),
                    detail: tr("按住说出指令，松开后自动识别并开始处理。", "Hold while speaking, then release to send your command."),
                    warning: sharedWarning == nil ? input.talkShortcutNote : nil,
                    emphasized: true
                ),
                ShortcutRow(
                    id: "open",
                    keycaps: [input.open?.display ?? tr("未设置", "Not set")],
                    spokenShortcut: spoken(input.open),
                    title: tr("打开指令框", "Open command box"),
                    detail: tr("在任意应用上唤起灵动岛，可直接打字或查看状态。", "Summon the island from any app to type or check status."),
                    warning: sharedWarning == nil ? input.openShortcutNote : nil
                ),
                ShortcutRow(
                    id: "emergency-stop",
                    keycaps: ["Esc", "Esc"],
                    spokenShortcut: tr("连按两次 Esc", "press Esc twice"),
                    title: tr("紧急停止", "Emergency stop"),
                    detail: endTurnDetail
                ),
            ]
            let wakeZh = openDisplay.map { "按 \($0) 或点菜单栏图标" } ?? "点菜单栏 StarDive 图标"
            let wakeEn = openDisplay.map { "press \($0) or click the menu bar icon" } ?? "click the menu bar icon"
            findTipText = tr(
                "平时小岛会自动收起不挡视线，随时\(wakeZh)唤起，拖动可调整位置。",
                "The island hides when idle—\(wakeEn) anytime, or drag to move."
            )
        } else {
            let voiceDisplay = input.voiceShortcutNote == nil ? input.voiceToggle?.display : nil
            let taskDisplay = input.taskShortcutNote == nil ? input.taskToggle?.display : nil
            let sharedWarning: String? =
                (input.voiceShortcutNote != nil && input.voiceShortcutNote == input.taskShortcutNote)
                ? input.voiceShortcutNote : nil
            shortcutsWarning = sharedWarning

            let muteActionZh = voiceDisplay.map { "点小岛静音或按 \($0)" } ?? "点小岛右侧麦克风图标静音"
            let muteActionEn = voiceDisplay.map { "mute on the island or press \($0)" } ?? "click the island mic button"
            let stopActionZh = taskDisplay.map { "直接动鼠标或按 \($0) 停止。" } ?? "直接动鼠标即可立刻接手。"
            let stopActionEn = taskDisplay.map { "move the mouse or press \($0)." } ?? "move the mouse anytime."
            let usesLeftShift = input.voiceToggle?.requiresEventTap == true || input.taskToggle?.requiresEventTap == true
            let taskDetailZh = usesLeftShift
                ? "立刻终止正在执行的操作，不改变麦克风开麦或静音状态（右 Shift 正常输入大写）。"
                : "立刻终止正在执行的操作，不改变麦克风开麦或静音状态。"
            let taskDetailEn = usesLeftShift
                ? "Stops the active task without changing mic mute state. Right Shift still types capitals."
                : "Stops the active task without changing mic mute state."

            habits = [
                Habit(
                    id: "mute-habit",
                    symbol: "mic.slash.fill",
                    badge: tr("必知", "Important"),
                    title: tr("不说话或离开，记得及时静音", "Mute when done or away"),
                    detail: tr(
                        "开麦后会持续收音，不点静音就会一直开着\(autoPauseZh)。不说话或离开电脑前，请\(muteActionZh)；静音不会打断正在执行的任务。",
                        "The mic stays open until you mute it\(autoPauseEn). Before stepping away or chatting, \(muteActionEn)—muting won't stop a running task."
                    )
                ),
                Habit(
                    id: "mouse-habit",
                    symbol: "hand.raised.fill",
                    badge: tr("防中断", "Hands off"),
                    title: tr("执行任务时，先别碰鼠标", "Hands off the mouse while running"),
                    detail: tr(
                        "前台操作电脑时，移动鼠标或敲键盘会立刻触发安全接管，导致当前任务中断停止。等待完成即可；想自己接手，\(stopActionZh)",
                        "In Drive mode, moving the mouse or typing immediately interrupts the task and hands control back. Wait to finish, or \(stopActionEn)"
                    )
                ),
            ]
            shortcuts = [
                ShortcutRow(
                    id: "voice-toggle",
                    keycaps: [input.voiceToggle?.display ?? tr("未设置", "Not set")],
                    spokenShortcut: spoken(input.voiceToggle),
                    title: tr("唤醒小岛 / 开麦与静音", "Wake island / Mute & unmute"),
                    detail: tr(
                        "待命按一次唤起开麦；收音中按一次只关麦（不中断任务），也可点小岛右侧麦克风图标。",
                        "Wake and open the mic, or press again to mute without stopping a task."
                    ),
                    warning: sharedWarning == nil ? input.voiceShortcutNote : nil,
                    emphasized: voiceDisplay != nil
                ),
                ShortcutRow(
                    id: "task-toggle",
                    keycaps: [input.taskToggle?.display ?? tr("未设置", "Not set")],
                    spokenShortcut: spoken(input.taskToggle),
                    title: tr("仅停止当前任务", "Stop current task only"),
                    detail: tr(taskDetailZh, taskDetailEn),
                    warning: sharedWarning == nil ? input.taskShortcutNote : nil
                ),
                ShortcutRow(
                    id: "end-turn",
                    keycaps: ["Esc", "Esc"],
                    spokenShortcut: tr("连按两次 Esc", "press Esc twice"),
                    title: tr("结束本轮（停任务并关麦）", "End turn (stop task & mute)"),
                    detail: endTurnDetail
                ),
            ]
            let wakeZh = voiceDisplay.map { "按 \($0) 或点菜单栏图标" } ?? "点菜单栏 StarDive 图标"
            let wakeEn = voiceDisplay.map { "press \($0) or click the menu bar icon" } ?? "click the menu bar icon"
            findTipText = tr(
                "静音后小岛 6 秒自动收起不挡视线，随时\(wakeZh)唤起，拖动可调整位置。",
                "After muting, the island hides in 6s—\(wakeEn) anytime, or drag to move."
            )
        }

        let confirmTipText: String
        if input.directRealtimeActions {
            confirmTipText = tr(
                "本地直连会立即执行桌面动作。动鼠标或连按两次 Esc 可停止，任务中也可从菜单栏选「停止任务」。",
                "Direct local mode acts immediately. Move the mouse, press Esc twice or use Stop Task."
            )
        } else if !input.confirmRisky {
            confirmTipText = tr(
                "当前已关闭敏感操作确认；可在「设置 → 安全」中重新开启付款、删除前确认。",
                "Sensitive-action confirmation is currently off; re-enable it anytime in Settings > Safety."
            )
        } else if !input.supportsLiveVoice {
            confirmTipText = tr(
                "无法语音确认时，StarDive 会跳过需要确认的步骤。你可以在原应用中手动完成。",
                "Without voice confirmation, StarDive skips the step. Complete it manually in the app."
            )
        } else {
            confirmTipText = tr(
                "遇到付款、删除等确认请求时，请先核对右上角卡片中的操作和对象，再按提示回答。",
                "Before confirming a payment or deletion, review the action and target on the card at the top right."
            )
        }

        let finalHabits = habits.map {
            Habit(id: $0.id, symbol: $0.symbol, badge: $0.badge, title: $0.title, detail: $0.detail,
                  spokenDetail: spokenCopy($0.detail, shortcuts: activeShortcuts))
        }
        let tips = [
            Tip(id: "island-find", symbol: "menubar.rectangle", text: findTipText,
                spokenText: spokenCopy(findTipText, shortcuts: activeShortcuts)),
            Tip(id: "confirm-safe", symbol: "checkmark.shield", text: confirmTipText,
                spokenText: spokenCopy(confirmTipText, shortcuts: activeShortcuts)),
        ]

        return Snapshot(habits: finalHabits, shortcuts: shortcuts, shortcutsWarning: shortcutsWarning, tips: tips)
    }
}
