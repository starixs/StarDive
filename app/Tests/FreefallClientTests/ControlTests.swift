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

    @Test func labelOnlyDirectionsThatIdentifyOneControl() {
        let top = AXElementInfo(role: "AXButton", title: "下载", x: 20, y: 80, w: 70, h: 30, n: 1)
        var bottom = AXElementInfo(role: "AXButton", title: "下载", x: 21, y: 180, w: 70, h: 30, n: 3)
        let prompt = "请选择目标 #3 #1"
        #expect(VisibleControls.question(prompt, [top, bottom]) == "你指的是哪个？1. 下「下载」  2. 上「下载」")
        bottom.x = top.x + top.w
        #expect(VisibleControls.question(prompt, [top, bottom]) == "你指的是哪个？1. 右「下载」  2. 左「下载」")
        bottom.x -= 1
        bottom.y = top.y + top.h - 1
        #expect(VisibleControls.question(prompt, [top, bottom]) == "请按序号选择目标：1. 「下载」  2. 「下载」")
    }

    @Test func localControlsOnlyExposeNamesAndGeometry() throws {
        var field = AXElementInfo(role: "AXSearchField", title: "搜索", id: "internal", value: "private", x: 10, y: 20, w: 90, h: 20)
        let item = try #require(VisibleControls.label(field))
        #expect(item.title == "搜索")
        #expect(item.value == nil && item.id == nil)
        field.enabled = false
        #expect(VisibleControls.label(field) == nil)
        field.enabled = true
        field.layer = "dialog"
        #expect(VisibleControls.label(field) == nil)
        field.layer = nil
        field.role = "AXSecureTextField"
        #expect(VisibleControls.label(field) == nil)
        field.role = "AXTextArea"
        field.title = "发消息"
        let area = try #require(VisibleControls.label(field))
        #expect(area.role == "AXTextArea" && area.title == "发消息" && area.value == nil && area.id == nil)
    }
}
