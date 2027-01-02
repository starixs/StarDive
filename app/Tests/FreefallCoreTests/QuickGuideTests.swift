import Foundation
import Testing
@testable import FreefallCore

@Test func unifiedQuickGuideCoversMuteAndMouseHabitsWithConfiguredShortcuts() {
    let input = QuickGuide.Input(
        usesPushToTalk: false,
        voiceToggle: .defaultVoiceToggle,
        taskToggle: .defaultTaskToggle,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 5,
        voiceShortcutNote: nil,
        taskShortcutNote: nil,
        openShortcutNote: nil
    )
    let guide = QuickGuide.build(input)

    #expect(guide.habits.count == 2)
    let muteHabit = guide.habits[0]
    let mouseHabit = guide.habits[1]

    #expect(muteHabit.id == "mute-habit")
    #expect(muteHabit.title.contains(tr("静音", "Mute")))
    #expect(muteHabit.detail.contains(Shortcut.defaultVoiceToggle.display))
    #expect(muteHabit.detail.contains(tr("5 分钟", "5 min")))

    #expect(mouseHabit.id == "mouse-habit")
    #expect(mouseHabit.title.contains(tr("鼠标", "mouse")))
    #expect(mouseHabit.detail.contains(Shortcut.defaultTaskToggle.display))
    #expect(mouseHabit.detail.contains(tr("中断", "interrupt")))

    #expect(guide.shortcuts.count == 3)
    #expect(guide.shortcuts[0].keycaps == [Shortcut.defaultVoiceToggle.display])
    #expect(guide.shortcuts[0].emphasized)
    #expect(!guide.shortcuts[0].spokenShortcut.contains("⇧"))
    #expect(guide.shortcuts[1].keycaps == [Shortcut.defaultTaskToggle.display])
    #expect(guide.shortcuts[1].detail.contains("Right Shift") || guide.shortcuts[1].detail.contains("右 Shift"))
    #expect(guide.shortcuts[2].keycaps == ["Esc", "Esc"])
    #expect(guide.shortcuts[2].spokenShortcut == tr("连按两次 Esc", "press Esc twice"))
    let endTurn = guide.shortcuts[2].detail
    #expect(endTurn.contains(tr("右键点按菜单栏中的 StarDive", "right-click StarDive in the menu bar")))
    #expect(endTurn.contains(tr("「停止任务」", "Stop Task")))
    #expect(endTurn.contains(tr("另选「静音麦克风」", "Mute microphone")))
    #expect(guide.shortcutsWarning == nil)
    #expect(guide.shortcuts.allSatisfy { $0.warning == nil })

    #expect(guide.tips.count == 2)
    #expect(guide.tips[0].text.contains(Shortcut.defaultVoiceToggle.display))
    #expect(guide.tips[1].text.contains(tr("确认", "confirm")))
    #expect(guide.tips[1].text.contains(tr("右上角卡片", "card at the top right")))
    #expect(guide.tips[1].text.contains(tr("操作和对象", "action and target")))
}

@Test func unifiedQuickGuideDeduplicatesSharedWarningsAndAdaptsClearedShortcuts() {
    let customVoice = Shortcut(keyCode: 49, modifiers: [.option])
    let sharedPermNote = "Grant Accessibility permission"
    let shared = QuickGuide.build(QuickGuide.Input(
        usesPushToTalk: false,
        voiceToggle: .defaultVoiceToggle,
        taskToggle: .defaultTaskToggle,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 5,
        voiceShortcutNote: sharedPermNote,
        taskShortcutNote: sharedPermNote,
        openShortcutNote: nil
    ))
    #expect(shared.shortcutsWarning == sharedPermNote)
    #expect(shared.shortcuts.allSatisfy { $0.warning == nil })

    let distinct = QuickGuide.build(QuickGuide.Input(
        usesPushToTalk: false,
        voiceToggle: nil,
        taskToggle: customVoice,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 0,
        voiceShortcutNote: nil,
        taskShortcutNote: "Task shortcut taken",
        openShortcutNote: nil
    ))
    #expect(distinct.shortcutsWarning == nil)
    #expect(!distinct.habits[0].detail.contains(tr("0 分钟", "0 min")))
    #expect(distinct.habits[0].detail.contains(tr("自动暂停", "auto-pause")))
    #expect(distinct.shortcuts[0].keycaps == [tr("未设置", "Not set")])
    #expect(!distinct.shortcuts[0].emphasized)
    #expect(distinct.shortcuts[1].keycaps == [customVoice.display])
    #expect(distinct.shortcuts[1].warning == "Task shortcut taken")
    // Rebound off Left Shift: no stale Right Shift note.
    #expect(!distinct.shortcuts[1].detail.contains("Right Shift"))
    #expect(!distinct.shortcuts[1].detail.contains("右 Shift"))
}

@Test(arguments: ["voice", "task", "both"])
func quickGuideKeepsUnavailableBindingsOnlyInTheShortcutList(_ failed: String) {
    let voice = Shortcut.defaultVoiceToggle
    let task = Shortcut.defaultTaskToggle
    let input = QuickGuide.Input(
        usesPushToTalk: false,
        voiceToggle: voice,
        taskToggle: task,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 5,
        voiceShortcutNote: failed == "task" ? nil : "Unavailable",
        taskShortcutNote: failed == "voice" ? nil : "Unavailable",
        openShortcutNote: nil
    )
    let guide = QuickGuide.build(input)
    let voiceWorks = input.voiceShortcutNote == nil
    let taskWorks = input.taskShortcutNote == nil
    #expect(guide.habits[0].detail.contains(voice.display) == voiceWorks)
    #expect(guide.habits[0].spokenDetail.contains(QuickGuide.spoken(voice)) == voiceWorks)
    #expect(guide.tips[0].text.contains(voice.display) == voiceWorks)
    #expect(guide.tips[0].spokenText.contains(QuickGuide.spoken(voice)) == voiceWorks)
    #expect(guide.habits[1].detail.contains(task.display) == taskWorks)
    #expect(guide.habits[1].spokenDetail.contains(QuickGuide.spoken(task)) == taskWorks)
    #expect(guide.shortcuts[0].keycaps == [voice.display])
    #expect(guide.shortcuts[1].keycaps == [task.display])
    #expect(guide.shortcuts[0].emphasized == voiceWorks)
    #expect(guide.shortcuts[0].spokenShortcut == QuickGuide.spoken(voice))
    #expect(guide.shortcuts[1].spokenShortcut == QuickGuide.spoken(task))
    if failed == "both" {
        #expect(guide.shortcutsWarning == "Unavailable")
    } else {
        #expect(guide.shortcuts[0].warning == input.voiceShortcutNote)
        #expect(guide.shortcuts[1].warning == input.taskShortcutNote)
    }
}

@Test func quickGuideSpeaksTheWholeShortcutWhenOneKeyIsASuffix() {
    let voice = Shortcut(keyCode: 40, modifiers: [.cmd])
    let task = Shortcut(keyCode: 40, modifiers: [.shift, .cmd])
    let guide = QuickGuide.build(.init(
        usesPushToTalk: false, voiceToggle: voice, taskToggle: task,
        talk: .defaultTalk, open: .defaultOpen, idlePauseMinutes: 5,
        voiceShortcutNote: nil, taskShortcutNote: nil, openShortcutNote: nil
    ))
    #expect(guide.habits[1].detail.contains(task.display))
    #expect(guide.habits[1].spokenDetail.contains(QuickGuide.spoken(task)))
    #expect(guide.habits[0].spokenDetail.contains(QuickGuide.spoken(voice)))
}

@Test func pushToTalkAndSafetySettingsAdaptCopyAccurately() {
    var input = QuickGuide.Input(
        usesPushToTalk: true,
        voiceToggle: .defaultVoiceToggle,
        taskToggle: .defaultTaskToggle,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 5,
        voiceShortcutNote: nil,
        taskShortcutNote: nil,
        openShortcutNote: "Open shortcut taken",
        talkShortcutNote: "Talk shortcut taken",
        confirmRisky: false,
        directRealtimeActions: false,
        supportsLiveVoice: false
    )
    let localPtt = QuickGuide.build(input)

    #expect(localPtt.habits.count == 2)
    #expect(localPtt.habits[0].detail.contains(Shortcut.defaultTalk.display))
    #expect(!localPtt.habits[0].detail.contains(Shortcut.defaultVoiceToggle.display))
    let emergency = localPtt.shortcuts[2].detail
    #expect(emergency.contains(tr("右键点按菜单栏中的 StarDive", "right-click StarDive in the menu bar")))
    #expect(emergency.contains(tr("「停止任务」", "Stop Task")))
    #expect(!emergency.contains(tr("静音麦克风", "Mute microphone")))
    #expect(!emergency.contains("anytime"))
    #expect(localPtt.shortcuts[0].keycaps == [Shortcut.defaultTalk.display])
    #expect(localPtt.shortcuts[0].warning == "Talk shortcut taken")
    #expect(localPtt.shortcuts[1].keycaps == [Shortcut.defaultOpen.display])
    #expect(localPtt.shortcuts[1].warning == "Open shortcut taken")
    #expect(!localPtt.tips[0].text.contains(Shortcut.defaultOpen.display))
    #expect(!localPtt.tips[0].spokenText.contains(QuickGuide.spoken(.defaultOpen)))
    #expect(localPtt.tips[0].text.contains(tr("菜单栏", "menu bar")))
    #expect(localPtt.tips[1].text.contains(tr("已关闭", "off")))

    input.openShortcutNote = nil
    input.confirmRisky = true
    let restored = QuickGuide.build(input)
    #expect(restored.tips[0].text.contains(Shortcut.defaultOpen.display))
    #expect(restored.tips[0].spokenText.contains(QuickGuide.spoken(.defaultOpen)))
    #expect(restored.tips[1].text.contains(tr("跳过", "skips")))
    #expect(restored.tips[1].text.contains(tr("手动完成", "manually")))
    #expect(restored.tips[1].spokenText == restored.tips[1].text)

    let direct = QuickGuide.build(QuickGuide.Input(
        usesPushToTalk: false,
        voiceToggle: .defaultVoiceToggle,
        taskToggle: .defaultTaskToggle,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 5,
        voiceShortcutNote: nil,
        taskShortcutNote: nil,
        openShortcutNote: nil,
        confirmRisky: true,
        directRealtimeActions: true
    ))
    #expect(direct.tips[1].text.contains("Esc"))
    #expect(direct.tips[1].text.contains(tr("「停止任务」", "Stop Task")))
    #expect(!direct.tips[1].text.contains("anytime"))
    #expect(!direct.tips[1].text.contains(tr("口头回答", "spoken confirmation")))
}
