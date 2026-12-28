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
    #expect(guide.shortcutsWarning == nil)
    #expect(guide.shortcuts.allSatisfy { $0.warning == nil })

    #expect(guide.tips.count == 2)
    #expect(guide.tips[0].text.contains(Shortcut.defaultVoiceToggle.display))
    #expect(guide.tips[1].text.contains(tr("确认", "confirm")))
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

@Test func pushToTalkAndSafetySettingsAdaptCopyAccurately() {
    let localPtt = QuickGuide.build(QuickGuide.Input(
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
    ))

    #expect(localPtt.habits.count == 2)
    #expect(localPtt.habits[0].detail.contains(Shortcut.defaultTalk.display))
    #expect(!localPtt.habits[0].detail.contains(Shortcut.defaultVoiceToggle.display))
    #expect(localPtt.shortcuts[0].keycaps == [Shortcut.defaultTalk.display])
    #expect(localPtt.shortcuts[0].warning == "Talk shortcut taken")
    #expect(localPtt.shortcuts[1].keycaps == [Shortcut.defaultOpen.display])
    #expect(localPtt.shortcuts[1].warning == "Open shortcut taken")
    #expect(localPtt.tips[0].text.contains(Shortcut.defaultOpen.display))
    #expect(localPtt.tips[1].text.contains(tr("已关闭", "off")))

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
    #expect(!direct.tips[1].text.contains(tr("口头回答", "spoken confirmation")))
}
