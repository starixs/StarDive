import Foundation
import Testing
@testable import FreefallCore

/// Permission naming across macOS releases:
/// - macOS < 27: Accessibility / 辅助功能
/// - macOS 27.0–27.2: Device Control and Data Access / 设备控制和数据访问
/// - macOS >= 27.3: System & App Protection Override (public #1508)
@Suite struct ControlPermissionTests {
    func v(_ major: Int, _ minor: Int) -> OperatingSystemVersion {
        OperatingSystemVersion(majorVersion: major, minorVersion: minor, patchVersion: 0)
    }

    @Test func olderMacOSKeepsAccessibilityAndNoNote() {
        for version in [v(14, 0), v(26, 6)] {
            #expect(ControlPermission.name(version) == "Accessibility")
            #expect(ControlPermission.chineseName(version) == "辅助功能")
            #expect(ControlPermission.displayName(version, chinese: true) == "辅助功能")
            #expect(ControlPermission.displayName(version, chinese: false) == "Accessibility")
            #expect(ControlPermission.note(version) == nil)
            #expect(ControlPermission.chineseNote(version) == nil)
        }
    }

    @Test(arguments: [0, 1, 2])
    func macOS27BeforePoint3UsesDeviceControlAndDataAccess(minor: Int) {
        let version = v(27, minor)
        #expect(ControlPermission.name(version) == "Device Control and Data Access")
        #expect(ControlPermission.chineseName(version) == "设备控制和数据访问")
        #expect(ControlPermission.displayName(version, chinese: true) == "设备控制和数据访问")
        #expect(ControlPermission.displayName(version, chinese: false) == "Device Control and Data Access")
        #expect(ControlPermission.note(version)?.contains("Device Control and Data Access") == true)
        #expect(ControlPermission.chineseNote(version)?.contains("设备控制和数据访问") == true)
        #expect(ControlPermission.chineseNote(version)?.contains("辅助功能") == true)
    }

    @Test func macOS27Point3AndLaterNameTheOverridePage() {
        for version in [v(27, 3), v(27, 4), v(28, 0)] {
            #expect(ControlPermission.name(version) == "System & App Protection Override")
            #expect(ControlPermission.chineseName(version) == "系统与 App 保护覆盖")
            let note = ControlPermission.note(version) ?? ""
            #expect(note.contains("System & App Protection Override"))
            #expect(note.contains("choose only the apps StarDive may control"))
            #expect(note.contains("instead of Bypass System Protections"))
            #expect(ControlPermission.chineseNote(version)?.contains("系统与 App 保护覆盖") == true)
        }
    }
}
