import ApplicationServices
import Foundation
import FreefallCore
import Testing
@testable import FreefallClient

@Suite struct ControlTests {
    @Test func presentChoicesByPositionWithoutReusingStaleNumbers() {
        let rows = [AXElementInfo(role: "AXLink", title: "下载", x: 30, y: 50, w: 40, h: 20, n: 1),
                    AXElementInfo(role: "AXLink", title: "下载", x: 150, y: 50, w: 40, h: 20, n: 3)]
        #expect(VisibleControls.question("请选择目标 #1 #3", rows)?.contains("右") == true)
        #expect(VisibleControls.question("请选择目标 #2", rows) == nil)
        #expect(VisibleControls.question("请选择目标 #1", rows)?.contains("下载") == true)
    }

    @Test func localControlsExposeNamesGeometryAndDialogLayerSafely() throws {
        var field = AXElementInfo(role: "AXSearchField", title: "搜索", id: "internal", value: "private", x: 10, y: 20, w: 90, h: 20)
        let item = try #require(VisibleControls.label(field))
        #expect(item.title == "搜索")
        #expect(item.value == nil && item.id == nil && item.dialog == nil && item.layer == nil)
        field.enabled = false
        #expect(VisibleControls.label(field) == nil)
        field.enabled = true
        field.layer = "dialog"
        field.dialog = "  确认退出飞书？\n未保存内容可能丢失  "
        let dialogItem = try #require(VisibleControls.label(field))
        #expect(dialogItem.layer == "dialog")
        #expect(dialogItem.dialog == "确认退出飞书？ 未保存内容可能丢失")
        #expect(dialogItem.value == nil && dialogItem.id == nil)
        field.layer = "unknown_layer"
        #expect(VisibleControls.label(field) == nil)
        field.layer = nil
        field.dialog = nil
        field.role = "AXSecureTextField"
        #expect(VisibleControls.label(field) == nil)
        field.role = "AXTextArea"
        field.title = "发消息"
        let area = try #require(VisibleControls.label(field))
        #expect(area.role == "AXTextArea" && area.title == "发消息" && area.value == nil && area.id == nil)
        for extraRole in ["AXSwitch", "AXCheckBox", "AXRadioButton", "AXComboBox", "AXMenuItem"] {
            let extra = AXElementInfo(role: extraRole, title: "选项", x: 10, y: 20, w: 60, h: 24)
            #expect(VisibleControls.label(extra)?.role == extraRole)
        }
    }

    @Test func visibleControlsSelectPrioritizesDialogCapsAt40AndKeepsPartialOnBudget() throws {
        func makeRow(_ index: Int, role: String = "AXButton", title: String, id: String? = nil,
                     dialog: String? = nil, layer: String? = nil) -> ElementEntry<Int> {
            let info = AXElementInfo(role: role, title: title, id: id, value: "secret-\(index)",
                                     x: index * 10, y: 40, w: 50, h: 24, n: index, dialog: dialog, layer: layer)
            let snap = ElementSnapshot(role: role, name: title, frame: [Double(index * 10), 40, 50, 24],
                                       enabled: true, pid: 100)
            return ElementEntry(info: info, actionable: true, snapshot: snap, ref: index)
        }

        // 45 main-window controls + 2 dialog controls + 1 oversized-id control:
        // Dialog controls must sort first and survive the 40-control cap; oversized id skips only that row.
        var rows = (1...45).map { makeRow($0, title: "主按钮\($0)", id: "btn_\($0)") }
        rows.append(makeRow(90, title: "超大ID", id: String(repeating: "x", count: 141)))
        rows.append(makeRow(91, title: "退出", id: "quit_ok", dialog: "确认退出飞书？", layer: "dialog"))
        rows.append(makeRow(92, title: "取消", id: "quit_cancel", dialog: "确认退出飞书？", layer: "sheet"))

        let selected = VisibleControls.select(
            rows: rows,
            previous: nil,
            maxControls: VisibleControls.maxControls,
            budgetSeconds: 1.0,
            now: { 10.0 },
            isSame: ==,
            isVisible: { _, _ in true }
        )
        #expect(selected.count == VisibleControls.maxControls)
        #expect(selected.count == 40)
        #expect(selected[0].info.n == 1 && selected[0].info.title == "退出" && selected[0].info.layer == "dialog")
        #expect(selected[0].info.dialog == "确认退出飞书？" && selected[0].info.value == nil)
        #expect(selected[1].info.n == 2 && selected[1].info.title == "取消" && selected[1].info.layer == "sheet")
        #expect(selected.last?.info.n == 40)
        #expect(!selected.contains(where: { $0.info.title == "超大ID" }))

        // Standalone refresh with ONLY a changed dialog proves dialog text invalidates UUID reuse
        // (not masked by a prior sibling consuming the UUID).
        let changedDialogOnly = VisibleControls.select(
            rows: [makeRow(91, title: "退出", id: "quit_ok", dialog: "确认清空数据？", layer: "dialog")],
            previous: selected,
            maxControls: VisibleControls.maxControls,
            budgetSeconds: 1.0,
            now: { 11.0 },
            isSame: ==,
            isVisible: { _, _ in true }
        )
        #expect(changedDialogOnly.count == 1)
        #expect(changedDialogOnly[0].info.id != selected[0].info.id)

        // Stable ref UUID preserved across refreshes and never duplicated across identical siblings.
        let refreshed = VisibleControls.select(
            rows: [
                makeRow(91, title: "退出", id: "quit_ok", dialog: "确认退出飞书？", layer: "dialog"),
                makeRow(91, title: "退出", id: "quit_ok", dialog: "确认退出飞书？", layer: "dialog"),
            ],
            previous: selected,
            maxControls: VisibleControls.maxControls,
            budgetSeconds: 1.0,
            now: { 11.5 },
            isSame: ==,
            isVisible: { _, _ in true }
        )
        #expect(refreshed.count == 2)
        #expect(refreshed[0].info.id == selected[0].info.id)
        #expect(refreshed[1].info.id != refreshed[0].info.id)

        // Budget exhaustion breaks cleanly and returns verified controls collected so far (never drops all).
        var tick = 0.0
        let partial = VisibleControls.select(
            rows: rows,
            previous: nil,
            maxControls: VisibleControls.maxControls,
            budgetSeconds: 0.12,
            now: {
                let current = tick
                tick += 0.04
                return current
            },
            isSame: ==,
            isVisible: { _, _ in true }
        )
        #expect(partial.count == 2)
        #expect(partial[0].info.title == "退出" && partial[1].info.title == "取消")
    }

    @MainActor @Test func preferHidRejectsConflictingWireFlagsWithZeroDeliveryBadCommand() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 2)
        let mapping = Mapping(shotW: 800, shotH: 600, display: display)
        session.frames[1] = mapping
        session.latest = mapping
        session.executor.sharedDisplay = display
        var finished: [(WireCommand, ExecOutcome)] = []
        session.events.commandDone = { cmd, out in finished.append((cmd, out)) }

        let invalidCmds: [WireCommand] = [
            WireCommand(cmdID: "c1", line: "click 100 100", frameSeq: 1, mode: "drive", axOnly: true, preferHid: true),
            WireCommand(cmdID: "c2", line: "press #1", frameSeq: 1, mode: "drive", element: .init(table: "ui_1", n: 1), preferHid: true),
            WireCommand(cmdID: "c3", line: "press #1", frameSeq: 1, mode: "drive", preferHid: true),
            WireCommand(cmdID: "c3b", line: "point #1", frameSeq: 1, mode: "drive", preferHid: true),
            WireCommand(cmdID: "c3c", line: "box #1", frameSeq: 1, mode: "drive", preferHid: true),
            {
                var cmd = WireCommand(cmdID: "c4", line: "type \"hi\"", frameSeq: 1, mode: "drive", preferHid: true)
                cmd.after_click = "c0"
                return cmd
            }(),
            {
                var cmd = WireCommand(cmdID: "c5", line: "double 100 100", frameSeq: 1, mode: "drive", preferHid: true)
                cmd.open_folder = .init(table: "dir_1", n: 1)
                return cmd
            }(),
        ]
        for cmd in invalidCmds {
            session.queue.append(cmd)
            session.pump()
        }
        #expect(finished.count == invalidCmds.count)
        for (cmd, out) in finished {
            #expect(!out.ok, "expected failure for \(cmd.cmd_id)")
            #expect(out.error?.hasPrefix("bad_command:") == true, "got \(out.error ?? "nil") for \(cmd.cmd_id)")
            #expect(out.via == "none", "got via=\(out.via) for \(cmd.cmd_id)")
        }

        // readonly_mode precedes prefer_hid conflict check (Mac <-> Windows parity).
        finished.removeAll()
        let roConflict = WireCommand(cmdID: "c_ro", line: "click 100 100", frameSeq: 1, mode: "drive",
                                     axOnly: true, preferHid: true, readonlyMode: true)
        session.queue.append(roConflict)
        session.pump()
        #expect(finished.count == 1 && finished[0].1.error == "readonly_mode" && finished[0].1.via == "none")

        // prefer_hid: false does NOT trigger the prefer_hid conflict guard.
        finished.removeAll()
        let nonConflict = WireCommand(cmdID: "c_false", line: "press #1", frameSeq: 1, mode: "drive",
                                      element: .init(table: "ui_missing", n: 1), axOnly: true, preferHid: false)
        session.queue.append(nonConflict)
        session.pump()
        #expect(finished.count == 1 && finished[0].1.error == "stale_target" && finished[0].1.via == "none")
    }

    @Test func preferHidBypassesAXInterceptionWhileKeepingGate4Intact() throws {
        let poster = RecordingPoster()
        let exec = Executor(mode: .background, poster: poster)
        exec.preferAX = true
        let target = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        exec.processIdentity = { pid in pid == 42 ? target : nil }
        exec.targetAlive = { $0 == target }
        exec.screenClickProcess = { _ in target }
        var axHitCalled = false
        exec.pixelHit = { _, _ in
            axHitCalled = true
            return Executor.PixelHit(pid: 42, frame: CGRect(x: 90, y: 90, width: 40, height: 24),
                                     enabled: true, press: { .success })
        }
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 2)
        let mapping = Mapping(shotW: 800, shotH: 600, display: display)

        // Without preferHID: background directPixels click uses AX interception.
        let axOut = exec.execute(.click(x: 100, y: 100, button: .left, count: 1),
                                 mapping: mapping, directPixels: true, preferHID: false)
        #expect(axOut.ok && axOut.via == "ax-press" && axHitCalled)

        // With preferHID=true: AX interception is bypassed and events are posted directly.
        axHitCalled = false
        poster.clear()
        let hidOut = exec.execute(.click(x: 100, y: 100, button: .left, count: 1),
                                  mapping: mapping, directPixels: true, preferHID: true)
        #expect(hidOut.ok && hidOut.via == "pid-events" && !axHitCalled && !poster.log.isEmpty)

        // Gate 4 LocalAXGuard STILL runs and refuses high-risk targets even when preferHID=true.
        let guardExec = Executor(mode: .drive, poster: poster)
        guardExec.preferAX = true
        guardExec.localAXGuard = LocalAXGuard(
            outcomeReader: { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除")) },
            prompt: { _ in .cancelled("denied") }
        )
        poster.clear()
        let guarded = guardExec.execute(.click(x: 100, y: 100, button: .left, count: 1),
                                        mapping: mapping, directPixels: true, preferHID: true)
        #expect(!guarded.ok && guarded.error?.hasPrefix("local_ax_guard_cancelled") == true && guarded.via == "none")
        #expect(poster.log.isEmpty)
    }

    @MainActor @Test func preferHidConfirmHandoffAndTokenRetryRunEndToEnd() async throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let poster = RecordingPoster()
        let session = ClientSession(config: cfg, overlay: nil, poster: poster)
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 2)
        let mapping = Mapping(shotW: 800, shotH: 600, display: display)
        session.frames[1] = mapping
        session.latest = mapping
        session.executor.sharedDisplay = display
        let owner = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        session.executor.processIdentity = { $0 == 42 ? owner : nil }
        session.executor.targetAlive = { $0 == owner }
        session.executor.frontmostPID = { 42 }
        session.executor.screenClickProcess = { _ in owner }
        session.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除")) }
        session.history.record(seq: 1, ts: session.clock.now(), changedRect: nil)
        session.startLive(provider: LiveProviders.qwenDirect)
        session.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))

        func runAndWait(_ cmd: WireCommand) async throws -> ExecOutcome {
            var outcome: ExecOutcome?
            session.events.commandDone = { _, out in outcome = out }
            session.queue.append(cmd)
            session.pump()
            for _ in 0..<200 {
                if let outcome { return outcome }
                try await Task.sleep(nanoseconds: 5_000_000)
            }
            throw NSError(domain: "ControlTests", code: 1)
        }

        // 1. High-risk click with prefer_hid=true + confirm_handoff=true pauses with single-use confirm_token.
        let first = try await runAndWait(WireCommand(
            cmdID: "ph_1", line: "click 100 100", frameSeq: 1, mode: "drive",
            preferHid: true, epoch: 1, confirmHandoff: true
        ))
        #expect(!first.ok && first.error == "local_ax_guard_confirm" && first.via == "none")
        #expect(first.observed["posted"] == "0")
        let token = try #require(first.observed["confirm_token"])
        #expect(token.hasPrefix("cfm_"))
        #expect(poster.log.isEmpty)

        // 2. Retry with confirm_token + prefer_hid=true succeeds via HID events.
        let retry = try await runAndWait(WireCommand(
            cmdID: "ph_2", line: "click 100 100", frameSeq: 1, mode: "drive",
            preferHid: true, epoch: 2, confirmHandoff: true, confirmToken: token
        ))
        #expect(retry.ok && retry.via == "hid-events")
        #expect(!poster.log.isEmpty)
    }

    @Test func axSearchReportedRolePromotesAXSwitchAndSplitDeadlinesKeepCollectedRows() throws {
        // P2-2: AXCheckBox + AXSwitch promotes to AXSwitch and is collected as an actionable role.
        #expect(AXSearch.reportedRole(role: "AXCheckBox", subrole: "AXSwitch") == "AXSwitch")
        #expect(AXNode.pressRoles.contains("AXSwitch"))
        #expect(ElementReader.actionable.contains("AXSwitch"))

        // P1-1: Separate snapshotDeadline preserves rows collected up to collectDeadline,
        // prioritizes modal/dialog rows during snapshotting, and breaks cleanly on snapshot timeout.
        let found: [(Int, AXElementInfo, String?)] = [
            (1, AXElementInfo(role: "AXButton", title: "背景1", x: 10, y: 10, w: 40, h: 20), nil),
            (2, AXElementInfo(role: "AXButton", title: "背景2", x: 60, y: 10, w: 40, h: 20), nil),
            (3, AXElementInfo(role: "AXButton", title: "退出", x: 20, y: 80, w: 40, h: 20, dialog: "确认退出飞书？", layer: "dialog"), nil),
        ]
        var tick = 0.0
        let (entries, truncated) = ElementReader.buildTable(
            from: found,
            limit: 40,
            snapshotDeadline: 0.05,
            now: {
                let current = tick
                tick += 0.03
                return current
            },
            snapshot: { idx in
                ElementSnapshot(role: "AXButton", name: "n\(idx)", frame: [Double(idx * 10), 10, 40, 20], enabled: true, pid: 42)
            }
        )
        #expect(truncated)
        #expect(entries.count == 2)
        #expect(entries[0].info.title == "退出" && entries[0].info.layer == "dialog")
        #expect(entries[0].snapshot.dialog == "确认退出飞书？")
    }

    @Test func visibleControlGate4ProtectsDialogsGenericPlaceholdersAndPreservesApprovedRequests() {
        // 1. Risky dialog button requires Gate 4.
        let riskyDialog = AXElementInfo(role: "AXButton", title: "确认", id: "u1|ok", x: 10, y: 10, w: 60, h: 24,
                                        dialog: "永久删除文件？此操作不可撤销", layer: "dialog")
        #expect(ClientSession.visibleControlGate4Reason(row: riskyDialog, sensitiveIntent: false,
                                                        confirmRequestApproved: false, needsDirectReview: false) != nil)
        // 2. Non-risky Feishu quit modal button passes Gate 4 cleanly.
        let quitDialog = AXElementInfo(role: "AXButton", title: "退出", id: "u2|quit", x: 10, y: 10, w: 60, h: 24,
                                       dialog: "确认退出飞书？", layer: "dialog")
        #expect(ClientSession.visibleControlGate4Reason(row: quitDialog, sensitiveIntent: false,
                                                        confirmRequestApproved: false, needsDirectReview: false) == nil)
        // 3. Generic button inside unlabeled dialog/sheet triggers Gate 4.
        let unlabeledModal = AXElementInfo(role: "AXButton", title: "OK", id: "u3|", x: 10, y: 10, w: 60, h: 24,
                                           dialog: nil, layer: "dialog")
        #expect(ClientSession.visibleControlGate4Reason(row: unlabeledModal, sensitiveIntent: false,
                                                        confirmRequestApproved: false, needsDirectReview: false) == "unlabeled_modal_generic")
        // 4. sensitive_intent + generic control triggers Gate 4.
        let genericDirect = AXElementInfo(role: "AXButton", title: "确定", id: "u4|", x: 10, y: 10, w: 60, h: 24)
        #expect(ClientSession.visibleControlGate4Reason(row: genericDirect, sensitiveIntent: true,
                                                        confirmRequestApproved: false, needsDirectReview: true) == "sensitive_intent_generic")
        // 5. Risk word hidden in placeholder is folded into Gate 4 snapshot.
        let riskyPlaceholder = AXElementInfo(role: "AXTextField", title: "备注", placeholder: "输入转账金额", id: "u5|",
                                             x: 10, y: 10, w: 120, h: 24, layer: "popover")
        #expect(ClientSession.visibleControlGate4Reason(row: riskyPlaceholder, sensitiveIntent: false,
                                                        confirmRequestApproved: false, needsDirectReview: false) != nil)
        // 6. Hosted non-dialog/non-direct control and explicit confirm.request approvals are never dead-ended.
        let hostedSend = AXElementInfo(role: "AXButton", title: "发送", id: "u6|send", x: 10, y: 10, w: 60, h: 24)
        #expect(ClientSession.visibleControlGate4Reason(row: hostedSend, sensitiveIntent: false,
                                                        confirmRequestApproved: false, needsDirectReview: false) == nil)
        #expect(ClientSession.visibleControlGate4Reason(row: riskyDialog, sensitiveIntent: false,
                                                        confirmRequestApproved: true, needsDirectReview: true) == nil)

        // 7. confirmationsEnabled: false respects user preference (1:1 with pump reviewAct).
        #expect(ClientSession.visibleControlGate4Reason(row: riskyDialog, sensitiveIntent: true,
                                                        confirmRequestApproved: false, needsDirectReview: true,
                                                        confirmationsEnabled: false) == nil)

        // 8. Standalone AXPopover and AXMenu entries keep snapshot.dialog == nil and snapshot.layer == layer,
        // matching ElementContext.currentDialogText (nil) unless an enclosing AXDialog actually emerges.
        final class FakeContextNode: ContextNode {
            let role: String
            let subrole: String
            let title: String
            let label: String
            let value: String?
            var parent: FakeContextNode?
            var children: [FakeContextNode]
            init(role: String, subrole: String = "", title: String = "", label: String = "",
                 value: String? = nil, children: [FakeContextNode] = []) {
                self.role = role; self.subrole = subrole; self.title = title; self.label = label
                self.value = value; self.children = children
                for c in children { c.parent = self }
            }
        }
        for (containerRole, layerName) in [("AXPopover", "popover"), ("AXMenu", "menu")] {
            let itemNode = FakeContextNode(role: "AXMenuItem", title: "复制")
            _ = FakeContextNode(role: containerRole, children: [itemNode])
            let entry = ElementEntry(
                info: AXElementInfo(role: "AXMenuItem", title: "复制", x: 10, y: 10, w: 60, h: 24, layer: layerName),
                actionable: true,
                snapshot: ElementSnapshot(role: "AXMenuItem", name: "复制", frame: [10, 10, 60, 24], enabled: true, pid: 42),
                ref: 1
            )
            #expect(entry.snapshot.dialog == nil && entry.snapshot.layer == layerName)
            #expect(ElementContext.currentDialogText(from: itemNode.parent, mayRead: { _ in true }) == nil)

            // If a real AXDialog wraps the node later, currentDialogText becomes non-nil so TOCTOU catches it.
            let dialogNode = FakeContextNode(role: "AXWindow", subrole: "AXDialog", title: "确认删除？", children: [
                FakeContextNode(role: containerRole, children: [itemNode]),
            ])
            _ = dialogNode
            #expect(ElementContext.currentDialogText(from: itemNode.parent, mayRead: { _ in true }) == "确认删除？")
        }
    }

    @MainActor @Test func uiControlConfirmTokenRejectsCrossTableReplayAndTokenlessRunElementClearsPending() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 2)
        let mapping = Mapping(shotW: 800, shotH: 600, display: display)
        session.frames[1] = mapping
        session.latest = mapping
        session.executor.sharedDisplay = display
        session.handle(Envelope(type: EventType.taskUpdated, ts: 0, data: [
            "task_id": "t1", "state": "active", "title": "test", "origin": "user",
        ]))
        var finished: [(WireCommand, ExecOutcome)] = []
        session.events.commandDone = { cmd, out in finished.append((cmd, out)) }

        func makeControlTable(title: String, dialog: String, id: String) -> VisibleControls {
            let info = AXElementInfo(role: "AXButton", title: title, id: id, x: 20, y: 40, w: 60, h: 24,
                                     n: 1, dialog: dialog, layer: "dialog")
            let snap = ElementSnapshot(role: "AXButton", name: title, frame: [20, 40, 60, 24], enabled: true, pid: 42)
            let entry = ElementEntry(info: info, actionable: true, snapshot: snap, ref: AXNode.application(pid: 42))
            return VisibleControls(entries: [entry])
        }

        // 1. Mint a confirm_token for risky dialog control #1 on table A.
        let tableA = makeControlTable(title: "永久删除", dialog: "删除旧备份？", id: "u_a|del")
        session.visibleControls = tableA
        session.controlToken = tableA.token
        session.queue.append(WireCommand(
            cmdID: "u1", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: tableA.token, n: 1), confirmHandoff: true
        ))
        session.pump()
        #expect(finished.count == 1)
        #expect(!finished[0].1.ok && finished[0].1.error == "local_ax_guard_confirm")
        #expect(finished[0].1.observed["posted"] == "0")
        let tokenA = try #require(finished[0].1.observed["confirm_token"])
        #expect(session.controlToken == tableA.token)

        // 2. Replaying tokenA against a DIFFERENT table B (`press #1` on another control) must fail stale_target.
        let tableB = makeControlTable(title: "永久删除", dialog: "清空全部数据？", id: "u_b|wipe")
        session.visibleControls = tableB
        session.controlToken = tableB.token
        finished.removeAll()
        session.queue.append(WireCommand(
            cmdID: "u2", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: tableB.token, n: 1), confirmToken: tokenA
        ))
        session.pump()
        #expect(finished.count == 1 && !finished[0].1.ok && finished[0].1.error == "stale_target" && finished[0].1.via == "none")

        // 3. Mint another token on table B, then send a tokenless mutating runElement -> supersedes the pending token.
        session.visibleControls = tableB
        session.controlToken = tableB.token
        finished.removeAll()
        session.queue.append(WireCommand(
            cmdID: "u3", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: tableB.token, n: 1), confirmHandoff: true
        ))
        session.pump()
        let tokenB = try #require(finished[0].1.observed["confirm_token"])
        finished.removeAll()
        // Tokenless mutating element command supersedes pendingConfirmApproval.
        session.queue.append(WireCommand(
            cmdID: "u4", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: "e_missing", n: 1)
        ))
        session.pump()
        #expect(finished.count == 1 && finished[0].1.error == "stale_target")
        // Replaying tokenB now fails stale_target because u4 cleared it.
        finished.removeAll()
        session.visibleControls = tableB
        session.controlToken = tableB.token
        session.queue.append(WireCommand(
            cmdID: "u5", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: tableB.token, n: 1), confirmToken: tokenB
        ))
        session.pump()
        #expect(finished.count == 1 && !finished[0].1.ok && finished[0].1.error == "stale_target" && finished[0].1.via == "none")
    }

    @MainActor @Test func starDiveLiveTurnAllowsVisibleControlsWithoutActiveTaskWhileBlockingIdleAndMCP() async throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = true
        cfg.inputTap = false
        cfg.ownerToken = "owner-secret-token"
        let session = ClientSession(config: cfg, overlay: nil, poster: RecordingPoster())
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 2)
        let mapping = Mapping(shotW: 800, shotH: 600, display: display)
        session.frames[1] = mapping
        session.latest = mapping
        session.executor.sharedDisplay = display

        var finished: [(WireCommand, ExecOutcome)] = []
        session.events.commandDone = { cmd, out in finished.append((cmd, out)) }

        let info = AXElementInfo(role: "AXButton", title: "永久删除", id: "live_1|del", x: 20, y: 40, w: 60, h: 24,
                                 n: 1, dialog: "删除旧备份？", layer: "dialog")
        let snap = ElementSnapshot(role: "AXButton", name: "永久删除", frame: [20, 40, 60, 24], enabled: true, pid: 42)
        let table = VisibleControls(entries: [ElementEntry(info: info, actionable: true, snapshot: snap, ref: AXNode.application(pid: 42))])

        // 1. Before brainVerified & planning (idle / unverified), ui_* element command is strictly refused.
        session.visibleControls = table
        session.controlToken = table.token
        session.queue.append(WireCommand(
            cmdID: "l1", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: table.token, n: 1), epoch: 1, confirmHandoff: true
        ))
        session.pump()
        #expect(finished.count == 1 && !finished[0].1.ok && finished[0].1.error == "stale_target")

        // 2. Verify owner brain + enter active live turn (label.updated Working, NO task.updated / activeTaskID == nil).
        session.opened()
        let proof = try #require(session.expectedBrainProof)
        session.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
            "session": "s_live", "owner_proof": .string(proof),
        ]))
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Working"]))

        // Active live turn mints confirm_handoff token for ui_* dialog control even with activeTaskID == nil.
        finished.removeAll()
        session.visibleControls = table
        session.controlToken = table.token
        session.queue.append(WireCommand(
            cmdID: "l2", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: table.token, n: 1), epoch: 1, confirmHandoff: true
        ))
        session.pump()
        #expect(finished.count == 1 && !finished[0].1.ok && finished[0].1.error == "local_ax_guard_confirm")
        let token = try #require(finished[0].1.observed["confirm_token"])
        #expect(session.controlToken == table.token)

        // 3. Even if label flips to Listening while awaiting user confirmation, replaying with the matching
        //    confirm_token is authorized (reaches element execution instead of rejecting on activeTaskID == nil),
        //    and fresh queryControls while Listening is blocked without overwriting controlToken.
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Listening"]))
        #expect(session.controlToken == table.token)
        finished.removeAll()
        session.queue.append(WireCommand(
            cmdID: "l3", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: table.token, n: 1), epoch: 1, confirmToken: token
        ))
        session.pump()
        #expect(finished.isEmpty)
        #expect(session.controlToken == nil)
        for _ in 0..<200 where finished.isEmpty {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(finished.count == 1 && finished[0].1.error != "local_ax_guard_confirm")
        #expect(session.controlToken == nil)

        // 4. Normal Listening (without pending ui_* confirm), Paused, and user takeover all revoke controlToken.
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Working"]))
        session.visibleControls = table
        session.controlToken = table.token
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Listening"]))
        #expect(session.controlToken == nil)

        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Working"]))
        session.visibleControls = table
        session.controlToken = table.token
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Paused"]))
        #expect(session.controlToken == nil)

        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Working"]))
        session.visibleControls = table
        session.controlToken = table.token
        session.halt(nack: .userInput)
        #expect(session.controlToken == nil)

        // 5. MCP / model-origin task (activeTaskID != nil, origin == "model") MUST NOT bypass userDirectoryTask
        //    even on an owner-verified session with label == "Working"!
        session.handle(Envelope(type: EventType.taskUpdated, ts: 0, data: [
            "task_id": "mcp_1", "state": "active", "title": "delegated", "origin": "model",
        ]))
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Working"]))
        session.visibleControls = table
        session.controlToken = table.token
        finished.removeAll()
        session.queue.append(WireCommand(
            cmdID: "l4", line: "press #1", frameSeq: 1, mode: "drive",
            element: .init(table: table.token, n: 1), epoch: 2, confirmHandoff: true
        ))
        session.pump()
        #expect(finished.count == 1 && !finished[0].1.ok && finished[0].1.error == "stale_target")
    }

    @Test func axSearchCollectPrioritizesTransientAndFocusedWindowAndRespectsAllowedRolesAndDeadline() {
        struct FakeNode {
            let id: Int
            let role: String
            let subrole: String
            let title: String
            let frame: CGRect
            let children: [FakeNode]
        }
        func makeAttrs(_ n: FakeNode, _ names: [String]) -> AXAttributes {
            var map: [String: CFTypeRef] = [:]
            for name in names {
                switch name {
                case kAXRoleAttribute: map[name] = n.role as CFString
                case kAXSubroleAttribute: map[name] = n.subrole as CFString
                case kAXTitleAttribute: map[name] = n.title as CFString
                case kAXPositionAttribute:
                    var pt = n.frame.origin
                    if let v = AXValueCreate(.cgPoint, &pt) { map[name] = v }
                case kAXSizeAttribute:
                    var sz = n.frame.size
                    if let v = AXValueCreate(.cgSize, &sz) { map[name] = v }
                default: break
                }
            }
            return AXAttributes(values: map)
        }
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 1)
        let mapping = Mapping(shotW: 800, shotH: 600, display: display)
        let bgWin = FakeNode(id: 1, role: "AXWindow", subrole: "", title: "BG", frame: CGRect(x: 0, y: 0, width: 800, height: 600), children: [
            FakeNode(id: 2, role: "AXStaticText", subrole: "", title: "Noise", frame: CGRect(x: 10, y: 10, width: 50, height: 20), children: []),
            FakeNode(id: 3, role: "AXButton", subrole: "", title: "后台按钮", frame: CGRect(x: 10, y: 40, width: 60, height: 24), children: []),
        ])
        let fgWin = FakeNode(id: 4, role: "AXWindow", subrole: "", title: "FG", frame: CGRect(x: 0, y: 0, width: 800, height: 600), children: [
            FakeNode(id: 5, role: "AXCheckBox", subrole: "AXSwitch", title: "深色模式", frame: CGRect(x: 20, y: 40, width: 60, height: 24), children: []),
        ])
        let fgSheet = FakeNode(id: 6, role: "AXSheet", subrole: "", title: "确认退出飞书？", frame: CGRect(x: 100, y: 100, width: 300, height: 150), children: [
            FakeNode(id: 7, role: "AXButton", subrole: "", title: "退出", frame: CGRect(x: 140, y: 180, width: 60, height: 24), children: []),
        ])
        let bgSheet = FakeNode(id: 8, role: "AXSheet", subrole: "", title: "旧窗口提示", frame: CGRect(x: 100, y: 100, width: 300, height: 150), children: [
            FakeNode(id: 9, role: "AXButton", subrole: "", title: "后台弹窗按钮", frame: CGRect(x: 140, y: 180, width: 60, height: 24), children: []),
        ])
        // Front-to-back windows = [fgWin, bgWin]; reversed for LIFO roots = [bgWin, fgWin];
        // transient built from front-to-back windows = [fgSheet, bgSheet].
        let collected = AXSearch.collect(
            roots: [bgWin, fgWin],
            transient: [
                (node: fgSheet, layer: "sheet", dialog: "确认退出飞书？", row: nil),
                (node: bgSheet, layer: "sheet", dialog: "旧窗口提示", row: nil),
            ],
            mapping: mapping,
            limit: 40,
            maxNodes: 200,
            deadline: 10.0,
            allowedRoles: VisibleControls.allowedRoles,
            now: { 0.0 },
            read: makeAttrs,
            children: \.children,
            isSame: { $0.id == $1.id }
        )
        let titles = collected.map { $0.1.title ?? "" }
        #expect(!titles.contains("Noise")) // non-control AXStaticText filtered out by allowedRoles
        #expect(titles == ["退出", "后台弹窗按钮", "深色模式", "后台按钮"])
        #expect(collected[2].1.role == "AXSwitch")
    }

    @Test func preferHidBypassesBackgroundReplaceSelection() {
        let poster = RecordingPoster()
        let exec = Executor(mode: .background, poster: poster)
        exec.preferAX = true
        let target = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        exec.processIdentity = { $0 == 42 ? target : nil }
        exec.targetAlive = { $0 == target }
        exec.screenClickProcess = { _ in target }
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 800, heightPt: 600, scale: 2)
        let mapping = Mapping(shotW: 800, shotH: 600, display: display)

        var axSetCalled = false
        var fakeField = Executor.AXTextField(
            readValue: { "old" },
            isSettable: { _ in true },
            set: { _, _ in axSetCalled = true; return false }
        )
        fakeField.readRange = { NSRange(location: 0, length: 3) }

        // Control check: without preferHID, `type` enters replaceSelection and attempts AX set.
        exec.seedSelectedAllForTest(pid: 42, field: fakeField)
        let axOut = exec.execute(.type(text: "hello"), mapping: mapping, directPixels: false, preferHID: false)
        #expect(!axOut.ok && axOut.error == "replacement_unverified" && axSetCalled)

        // With preferHID=true: `type` bypasses replaceSelection completely and posts `pid-events`.
        axSetCalled = false
        poster.clear()
        exec.seedSelectedAllForTest(pid: 42, field: fakeField)
        let out = exec.execute(.type(text: "hello"), mapping: mapping, directPixels: false, preferHID: true)
        #expect(out.ok && out.via == "pid-events" && !axSetCalled && !poster.log.isEmpty)
    }
}
