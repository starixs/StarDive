import Foundation
@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

// Synchronous unit-test taps take the ticket that the view would capture when rendering.
@MainActor
private extension AppState {
    func offersHistoryDraft(_ row: TaskRecord) -> Bool {
        historyDraftTicket(for: row) != nil
    }

    func editHistoryDraft(_ row: TaskRecord) -> Bool {
        guard let ticket = historyDraftTicket(for: row) else { return false }
        return editHistoryDraft(row, ticket: ticket)
    }
}

private final class HistoryDraftPasteboard: PasteboardWriting {
    var writes = 0
    func write(_ text: String) -> Bool { writes += 1; return true }
}

@MainActor
private func historyDraftState() -> AppState {
    let state = onboardingState()
    state.tasks = []
    state.onboarded = true
    state.status = .connected
    state.brainSession = "local"
    state.openHistoryDraft = {}
    return state
}

@MainActor
@Test(arguments: ["done", "stopped"])
func historyDraftRequiresTheTicketFromTheDisplayedUpdate(_ terminal: String) throws {
    let state = historyDraftState()
    var opened = 0
    state.openHistoryDraft = { opened += 1 }
    let update = TaskUpdated(taskID: "1", state: terminal, title: "Open Calendar", origin: "user")
    state.taskUpdated(update)
    let row = try #require(state.tasks.first)
    let old = try #require(state.historyDraftTicket(for: row))
    state.taskUpdated(TaskUpdated(taskID: "1", state: terminal, title: row.title, origin: "model"))
    #expect(!state.editHistoryDraft(row, ticket: old))
    state.taskUpdated(update)
    let same = try #require(state.tasks.first)
    #expect(same == row)
    let fresh = try #require(state.historyDraftTicket(for: same))
    #expect(fresh != old)
    #expect(!state.editHistoryDraft(row, ticket: old))
    #expect(opened == 0 && state.draft.isEmpty)
    state.draft = " "
    #expect(!state.editHistoryDraft(same, ticket: fresh))
    #expect(state.draft == " ")
    state.draft = ""
    #expect(state.editHistoryDraft(same, ticket: fresh))
    #expect(opened == 1 && state.draft == row.title && state.pendingText.isEmpty)
}

@MainActor
@Test(arguments: ["done", "stopped"])
func historyDraftCannotCrossClientReplacement(_ terminal: String) throws {
    let state = historyDraftState()
    state.session = ClientSession(config: SessionConfig())
    defer { state.session = nil }
    state.taskUpdated(TaskUpdated(taskID: "1", state: terminal, title: "Open Calendar", origin: "user"))
    let row = try #require(state.tasks.first)
    let ticket = try #require(state.historyDraftTicket(for: row))
    state.session = ClientSession(config: SessionConfig())
    #expect(state.historyDraftTicket(for: row) == nil)
    #expect(!state.editHistoryDraft(row, ticket: ticket))
    #expect(state.draft.isEmpty && state.pendingText.isEmpty)
}

@MainActor
@Test(arguments: ["done", "stopped"])
func historyDraftRejectsAmbiguousRows(_ terminal: String) throws {
    let update = TaskUpdated(taskID: "1", state: terminal, title: "Open Calendar", origin: "user")
    for duplicateID in [true, false] {
        let state = historyDraftState()
        var opened = 0
        state.openHistoryDraft = { opened += 1 }
        let a = TaskRecord(id: "a", run: "local/1", title: "Open Calendar", state: terminal,
                           started: Date(timeIntervalSince1970: 1), mode: "drive")
        var b = a
        b.id = duplicateID ? "a" : "b"
        b.run = duplicateID ? "local/2" : "local/1"
        b.title = "Open Notes"
        state.tasks = [b, a]
        state.taskUpdated(update)
        let visible = try #require(state.tasks.first)
        #expect(!state.offersHistoryDraft(visible))
        #expect(!state.editHistoryDraft(visible))
        #expect(opened == 0 && state.draft.isEmpty && state.pendingText.isEmpty)
    }
}

@MainActor
@Test(arguments: ["done", "stopped"])
func historyDraftRejectsChangedOrRestoredRows(_ terminal: String) throws {
    let state = historyDraftState()
    let update = TaskUpdated(taskID: "1", state: terminal, title: "Open Calendar", origin: "user")
    state.taskUpdated(update)
    let original = try #require(state.tasks.first)
    state.tasks[0].title = "Open Notes"
    let changed = try #require(state.tasks.first)
    #expect(!state.offersHistoryDraft(changed))
    state.tasks = []
    state.tasks = [original]
    #expect(!state.offersHistoryDraft(original))
    #expect(!state.editHistoryDraft(original))
    #expect(state.draft.isEmpty)
}

@MainActor
@Test func historyStagesOnlyTheVisibleUserTitleWithoutSubmittingOrSaving() throws {
    let state = historyDraftState()
    let clipboard = HistoryDraftPasteboard()
    state.pasteboard = clipboard
    let client = ClientSession(config: SessionConfig())
    state.session = client
    let island = IslandSession(state: state)
    state.openHistoryDraft = { island.send(.edit) }
    defer { state.openHistoryDraft = nil; state.session = nil }
    state.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "  打开日历  ", notes: ["Result"], origin: "user"))
    let records = state.tasks
    let before = state.consent
    // Handling the original task can sync memory. The draft itself sends nothing.
    let sentBeforeEditing = client.connection.sentEvents
    let task = try #require(records.first)
    #expect(state.editHistoryDraft(task))
    #expect(state.draft == "打开日历" && island.phase == .typing)
    #expect(state.tasks == records && state.consent == before)
    #expect(clipboard.writes == 0 && client.connection.sentEvents == sentBeforeEditing)
    #expect(!state.live && !state.listening && !state.wantsLive && state.pendingText.isEmpty)
    #expect(!state.editHistoryDraft(task))
    #expect(state.historyDraftHelp == tr("请先处理正在编辑的草稿。", "Finish editing the current draft first."))
}

@MainActor
@Test func historyRejectsOldSelectionsMissingOriginsAndBusyEditors() throws {
    let state = historyDraftState()
    var opened = 0
    state.openHistoryDraft = { opened += 1 }
    let request = TaskUpdated(taskID: "2", state: "stopped", title: "Open Calendar", origin: "user")
    state.taskUpdated(request)
    let old = try #require(state.tasks.first)
    #expect(state.offersHistoryDraft(old) && state.canOpenHistoryDraft)
    state.label = .waiting
    #expect(!state.canOpenHistoryDraft && !state.editHistoryDraft(old))
    state.label = .idle
    state.status = .connecting
    #expect(!state.canOpenHistoryDraft && !state.editHistoryDraft(old))
    state.status = .connected
    state.needsDisclosure = true
    #expect(!state.canOpenHistoryDraft && !state.editHistoryDraft(old))
    state.needsDisclosure = false
    state.draft = " "
    #expect(!state.canOpenHistoryDraft)
    #expect(!state.editHistoryDraft(old) && state.draft == " ")
    state.draft = ""
    state.setIslandTyping(true)
    #expect(!state.editHistoryDraft(old))
    state.setIslandTyping(false)
    state.pendingText = ["waiting"]
    #expect(!state.editHistoryDraft(old))
    state.pendingText = []
    state.questionOptions = ["继续"]
    #expect(!state.editHistoryDraft(old))
    state.questionOptions = []
    state.turnProgress = .question
    #expect(!state.editHistoryDraft(old))
    state.turnProgress = .idle
    state.reviewingReplay = true
    #expect(!state.editHistoryDraft(old))
    state.reviewingReplay = false
    state.live = true
    #expect(!state.editHistoryDraft(old))
    state.live = false
    state.brainSession = "next"
    #expect(!state.editHistoryDraft(old))
    state.brainSession = "local"
    #expect(!state.editHistoryDraft(old))
    state.taskUpdated(TaskUpdated(taskID: "2", state: "stopped", title: "Open Notes", origin: "user"))
    #expect(!state.editHistoryDraft(old))
    for taskState in ["active", "queued", "unknown"] {
        state.taskUpdated(TaskUpdated(taskID: "2", state: taskState, title: "Open Calendar", origin: "user"))
        let row = try #require(state.tasks.first)
        #expect(!state.offersHistoryDraft(row))
        #expect(!state.editHistoryDraft(row))
        // End a running task normally before testing a different lifecycle.
        state.taskUpdated(request)
    }
    state.taskUpdated(TaskUpdated(taskID: "2", state: "done", title: "Open Calendar", origin: "user", needsInput: true))
    let question = try #require(state.tasks.first)
    #expect(!state.offersHistoryDraft(question))
    for origin in [nil, "model"] as [String?] {
        state.taskUpdated(TaskUpdated(taskID: "2", state: "stopped", title: "Open Calendar", origin: origin))
        #expect(!state.editHistoryDraft(old))
    }
    state.taskUpdated(request)
    let current = try #require(state.tasks.first)
    let restored = historyDraftState()
    restored.tasks = [current]
    #expect(!restored.editHistoryDraft(current))
    state.tasks.removeAll()
    #expect(!state.editHistoryDraft(current))
    #expect(opened == 0 && state.draft.isEmpty && state.pendingText.isEmpty)
    state.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "Open Calendar", origin: "user"))
    #expect(!state.canOpenHistoryDraft)
    state.taskUpdated(request)
    let fresh = try #require(state.tasks.first)
    #expect(state.canOpenHistoryDraft)
    #expect(state.editHistoryDraft(fresh))
    #expect(opened == 1 && state.draft == "Open Calendar")
    state.taskUpdated(TaskUpdated(taskID: "2", state: "stopped", title: "Open Notes", origin: "user"))
    #expect(state.draft == "Open Calendar" && opened == 1)
}

@MainActor
@Test func historyDraftFollowsSearchAndTheLatestTaskOrigin() throws {
    let state = historyDraftState()
    let first = TaskUpdated(taskID: "fb_1", state: "done", title: "Open Notes", origin: "user")
    state.taskUpdated(first)
    let userRow = try #require(state.tasks.first)
    #expect(state.offersHistoryDraft(userRow))
    state.taskUpdated(TaskUpdated(taskID: "fb_2", state: "done", title: "Open Calendar", origin: "model"))
    let filtered = try #require(HistoryView.detailTask(from: state.tasks, matching: "Calendar", selection: userRow.id))
    #expect(!state.offersHistoryDraft(filtered) && !state.editHistoryDraft(filtered))
    #expect(HistoryView.detailTask(from: state.tasks, matching: "Notes", selection: userRow.id) == userRow)
    state.taskUpdated(TaskUpdated(taskID: "fb_1", state: "done", title: first.title, origin: "model"))
    #expect(!state.offersHistoryDraft(userRow) && !state.editHistoryDraft(userRow))
    state.taskUpdated(TaskUpdated(taskID: "fb_3", state: "done", title: "Open [redacted]", origin: "user"))
    let masked = try #require(state.tasks.first)
    #expect(!state.offersHistoryDraft(masked) && !state.editHistoryDraft(masked))
    #expect(state.draft.isEmpty)
}

@Test func historyNeverStagesAFilteredOrMaskedFragment() {
    #expect(HistoryText.draftTitle("Open Calendar") == "Open Calendar")
    #expect(HistoryText.draftTitle("整理待办，按日期排序。") == "整理待办，按日期排序。")
    for title in ["", " ", "Please type [typed 4 chars]", "Open [REDACTED]", "已脱敏",
                  "输入验证码", "密碼", "Password", "API key", "Enter PIN", "Passcode",
                  "123456", "12 34 56", "****", "@team", "Open... ", "next\nline", " stop ",
                  String(repeating: "x", count: MemoryStore.maxEntryChars)] {
        #expect(HistoryText.draftTitle(title) == nil)
    }
}

@Test func historyDetailIgnoresASelectionHiddenBySearch() {
    let date = Date(timeIntervalSince1970: 0)
    let unrelated = TaskRecord(id: "1", title: "Shopping", state: "done", started: date, mode: "drive")
    let matching = TaskRecord(id: "2", title: "Draft notes", state: "done", started: date, mode: "drive")

    #expect(HistoryView.detailTask(from: [unrelated, matching], matching: "NOTES", selection: unrelated.id)?.id == matching.id)
    #expect(HistoryView.detailTask(from: [unrelated], matching: "notes", selection: unrelated.id) == nil)
    #expect(HistoryView.detailTask(from: [unrelated, matching], matching: "", selection: unrelated.id)?.id == unrelated.id)
}

@Test func historySearchIgnoresLeadingAndTrailingWhitespace() {
    let date = Date(timeIntervalSince1970: 0)
    let unrelated = TaskRecord(id: "1", title: "Shopping", state: "done", started: date, mode: "drive")
    let matching = TaskRecord(id: "2", title: "Draft notes", state: "done", started: date, mode: "drive")
    let tasks = [unrelated, matching]

    #expect(HistoryView.filter(tasks, matching: "  draft notes\n") == [matching])
    #expect(HistoryView.detailTask(from: tasks, matching: "\t \n", selection: unrelated.id)?.id == unrelated.id)
    #expect(HistoryView.filter(tasks, matching: "draft  notes").isEmpty)
}

@Test func historyDistinguishesQueuedAndStoppedTasks() {
    var task = TaskRecord(id: "1", title: "Draft", state: "queued", started: .distantPast, mode: "drive")
    #expect(task.historyStatus.glyph == .todo)
    #expect(task.historyStatus.label == "Queued")

    task.state = "stopped"
    #expect(task.historyStatus.glyph == .failed)
    #expect(task.historyStatus.label == "Stopped")

    task.state = "done"
    #expect(task.historyStatus.glyph == .done)
    #expect(task.historyStatus.label == "Completed")
}
