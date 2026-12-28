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
    #expect(mouseHabit.detail.contains(tr("暂停", "interrupt")))

    #expect(guide.shortcuts.count == 3)
    #expect(guide.shortcuts[0].keycaps == [Shortcut.defaultVoiceToggle.display])
    #expect(guide.shortcuts[1].keycaps == [Shortcut.defaultTaskToggle.display])
    #expect(guide.shortcuts[2].keycaps == ["Esc", "Esc"])
    #expect(guide.shortcuts.allSatisfy { $0.warning == nil })

    #expect(guide.tips.count == 2)
    #expect(guide.tips[0].text.contains(Shortcut.defaultVoiceToggle.display))
    #expect(guide.tips[1].text.contains(tr("确认", "confirm")))
}

@Test func unifiedQuickGuideReflectsCustomClearedShortcutsDisabledAutoPauseAndWarnings() {
    let customVoice = Shortcut(keyCode: 49, modifiers: [.option])
    let input = QuickGuide.Input(
        usesPushToTalk: false,
        voiceToggle: customVoice,
        taskToggle: nil,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 0,
        voiceShortcutNote: "Needs Accessibility",
        taskShortcutNote: nil,
        openShortcutNote: nil
    )
    let guide = QuickGuide.build(input)

    #expect(guide.habits[0].detail.contains(customVoice.display))
    #expect(guide.habits[0].detail.contains(tr("自动暂停", "auto-pause")))
    #expect(!guide.habits[0].detail.contains(tr("0 分钟", "0 min")))
    #expect(guide.shortcuts[0].keycaps == [customVoice.display])
    #expect(guide.shortcuts[0].warning == "Needs Accessibility")
    #expect(guide.shortcuts[1].keycaps == [tr("未设置", "Not set")])
    #expect(!guide.habits[1].detail.contains(Shortcut.defaultTaskToggle.display))
}

@Test func pushToTalkQuickGuideAdaptsShortcutsWithoutLeftShiftHints() {
    let input = QuickGuide.Input(
        usesPushToTalk: true,
        voiceToggle: .defaultVoiceToggle,
        taskToggle: .defaultTaskToggle,
        talk: .defaultTalk,
        open: .defaultOpen,
        idlePauseMinutes: 5,
        voiceShortcutNote: nil,
        taskShortcutNote: nil,
        openShortcutNote: "Open shortcut taken"
    )
    let guide = QuickGuide.build(input)

    #expect(guide.habits.count == 2)
    #expect(!guide.habits[0].detail.contains(Shortcut.defaultVoiceToggle.display))
    #expect(guide.shortcuts.count == 3)
    #expect(guide.shortcuts[0].keycaps == [Shortcut.defaultTalk.display])
    #expect(guide.shortcuts[1].keycaps == [Shortcut.defaultOpen.display])
    #expect(guide.shortcuts[1].warning == "Open shortcut taken")
    #expect(guide.shortcuts[2].keycaps == ["Esc", "Esc"])
    #expect(guide.tips[0].text.contains(Shortcut.defaultOpen.display))
}
