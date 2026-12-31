import AppKit
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct ApplicationNamesTests {
    private struct Running: ApplicationNames.Running {
        var bundleIdentifier: String?
        var localizedName: String?
        var executableURL: URL?
        var bundleURL: URL?
        var activationPolicy: NSApplication.ActivationPolicy = .regular
    }

    @Test func runningAppNameTiesNeverFallThrough() {
        let a = URL(fileURLWithPath: "/Fixture/A.app", isDirectory: true)
        let b = URL(fileURLWithPath: "/Fixture/B.app", isDirectory: true)
        let tool = URL(fileURLWithPath: "/Fixture/Tool", isDirectory: false)
        let one = Running(bundleIdentifier: "demo.writer", localizedName: "Writer", executableURL: tool, bundleURL: a)
        let two = Running(bundleIdentifier: "demo.writer", localizedName: "Writer", executableURL: tool, bundleURL: b)
        for order in [[one, two], [two, one]] {
            for name in ["demo.writer", "WRITER", "Tool"] {
                let result = ApplicationNames.running(name, in: order) { .app(path: "/Fixture/Fallback.app") }
                #expect(result == nil)
            }
        }
    }

    @Test func runningNamesKeepTheirPriorityAndCanShareABundle() {
        let a = URL(fileURLWithPath: "/Fixture/A.app", isDirectory: true)
        let b = URL(fileURLWithPath: "/Fixture/B.app", isDirectory: true)
        let one = Running(bundleIdentifier: "demo.writer", localizedName: "Writer", bundleURL: a)
        let two = Running(localizedName: "demo.writer", executableURL: b.appendingPathComponent("Writer"), bundleURL: b)
        func resolve(_ name: String, _ apps: [Running]) -> OpenTarget? {
            ApplicationNames.running(name, in: apps) { .app(path: "/Fixture/Fallback.app") }
        }
        #expect(resolve("demo.writer", [two, one]) == .app(path: a.path))
        #expect(resolve("Writer", [two, one]) == .app(path: a.path))
        #expect(resolve("Writer", [one, one]) == .app(path: a.path))
        #expect(resolve("Writer", [one, Running(localizedName: "Writer")]) == nil)
        #expect(resolve("Writer", [Running(localizedName: "Writer")]) == .app(path: "/Fixture/Fallback.app"))
        #expect(resolve("Writer", [Running(localizedName: "Writer"), Running(localizedName: "Writer")]) == nil)
        #expect(resolve("Unknown", [one]) == .app(path: "/Fixture/Fallback.app"))

        let missing = Running(bundleIdentifier: "demo.writer")
        let alias = Running(localizedName: "demo.writer", bundleURL: a)
        #expect(resolve("demo.writer", [missing, two, alias]) == nil)
        #expect(resolve("demo.writer", [alias, two, missing]) == nil)
        #expect(resolve("demo.writer", [missing, two]) == .app(path: b.path))
        #expect(resolve("Writer", [Running(localizedName: "Writer"), two]) == .app(path: b.path))
    }

    @Test func localizedNameOpensTheHostOnceInEitherMode() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let name = "画板"
        let host = try writeApp(in: dir, file: "Canvas", localized: name)
        let helper = try writeApp(in: host.appendingPathComponent("Contents/MacOS"), file: "Worker")
        let agent = try writeApp(in: host.appendingPathComponent("Contents/Library/LoginItems"), file: "Agent")
        let main = Running(localizedName: name, bundleURL: host)
        let worker = Running(bundleIdentifier: "example.worker", localizedName: name, bundleURL: helper,
                             activationPolicy: .accessory)
        let login = Running(localizedName: name, bundleURL: agent, activationPolicy: .prohibited)
        for apps in [[worker, main], [main, worker, login, main], [login, worker, main]] {
            for mode in InputMode.allCases {
                let ex = Executor(mode: mode, poster: RecordingPoster())
                ex.resolveOpen = { query in ApplicationNames.running(query, in: apps) { nil } }
                var targets: [OpenTarget] = []
                var activations: [Bool] = []
                ex.performOpen = { target, activate in
                    targets.append(target)
                    activations.append(activate)
                    return nil
                }
                ex.runningPID = { _ in nil }
                #expect(ex.open(name).ok)
                #expect(targets == [.app(path: host.path)])
                #expect(activations == [mode == .drive])
                #expect(ex.resolveOpen("example.worker") == .app(path: helper.path))
            }
        }
    }

    @Test func helperExceptionRequiresOneMatchingHostAndOnlyItsOwnHelpers() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let host = try writeApp(in: dir, file: "Canvas")
        let worker = try writeApp(in: host.appendingPathComponent("Contents/Helpers"))
        let sibling = try writeApp(in: host.appendingPathComponent("Contents/Helpers"))
        let outside = try writeApp(in: dir, file: "Other")
        let lookalike = try writeApp(in: host.appendingPathComponent("Contents-copy"))
        let link = host.appendingPathComponent("Contents/Helpers/Linked.app")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: outside)
        let alias = dir.appendingPathComponent("Alias.app")
        try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: worker)
        let missing = host.appendingPathComponent("Contents/Helpers/Missing.app")
        let main = Running(localizedName: "Canvas", bundleURL: host)
        let helper = Running(localizedName: "Canvas", bundleURL: worker, activationPolicy: .accessory)
        let other = Running(localizedName: "Canvas", bundleURL: sibling, activationPolicy: .accessory)
        let groups = [
            [helper, other],
            [main, helper, Running(localizedName: "Canvas", bundleURL: outside)],
            [main, Running(localizedName: "Canvas", bundleURL: worker)],
            [main, helper, Running(localizedName: "Canvas", activationPolicy: .accessory)],
        ] + [outside, lookalike, link, alias, missing].map {
            [main, Running(localizedName: "Canvas", bundleURL: $0, activationPolicy: .accessory)]
        }
        for apps in groups {
            for order in [apps, Array(apps.reversed())] {
                #expect(ApplicationNames.running("Canvas", in: order) { .app(path: host.path) } == nil)
            }
        }
    }

    @Test func nestedBundleDoesNotBreakIdentifierOrExecutableTies() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let host = try writeApp(in: dir, file: "Canvas")
        let helper = try writeApp(in: host.appendingPathComponent("Contents/MacOS"))
        let tool = host.appendingPathComponent("Contents/MacOS/Tool")
        let main = Running(bundleIdentifier: "demo.canvas", executableURL: tool, bundleURL: host)
        let agent = Running(bundleIdentifier: "demo.canvas", executableURL: tool, bundleURL: helper,
                            activationPolicy: .accessory)
        for name in ["demo.canvas", "Tool"] {
            #expect(ApplicationNames.running(name, in: [main, agent]) { .app(path: host.path) } == nil)
        }
    }

    /// A locale this Mac does not use, so the name is only in another language.
    private func otherLocale() throws -> String {
        try #require(Locale.availableIdentifiers.sorted().first { $0.count == 2 && !Locale.preferredLanguages.contains($0) })
    }

    /// Metadata only. The test bundles contain no executable.
    @discardableResult
    private func writeApp(in directory: URL, file: String = UUID().uuidString, id: String? = nil,
                          name: String = UUID().uuidString, localized alias: String? = nil) throws -> URL {
        let url = directory.appendingPathComponent("\(file).app")
        let contents = url.appendingPathComponent("Contents")
        try FileManager.default.createDirectory(at: contents, withIntermediateDirectories: true)
        let info = ["CFBundleIdentifier": id ?? "example.\(UUID().uuidString)",
                    "CFBundleName": name, "CFBundlePackageType": "APPL"]
        try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
            .write(to: contents.appendingPathComponent("Info.plist"))
        if let alias {
            let resources = contents.appendingPathComponent("Resources/\(try otherLocale()).lproj")
            try FileManager.default.createDirectory(at: resources, withIntermediateDirectories: true)
            try PropertyListSerialization.data(fromPropertyList: ["CFBundleDisplayName": alias], format: .xml, options: 0)
                .write(to: resources.appendingPathComponent("InfoPlist.strings"))
        }
        return url
    }

    private func tempDir() -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    }

    private func path(_ target: OpenTarget?) -> String? {
        guard case .app(let path) = target else { return nil }
        return URL(fileURLWithPath: path).resolvingSymlinksInPath().path
    }

    private func real(_ url: URL) -> String { url.resolvingSymlinksInPath().path }

    @Test func exactLocalizedNameResolvesOnlyOneBundle() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let name = "Δ42 Tools"
        let first = try writeApp(in: dir, localized: name)
        let id = try #require(Bundle(url: first)?.bundleIdentifier)
        func resolve(_ query: String) -> OpenTarget? {
            ApplicationNames.installed(query, directories: [dir.path])
        }
        #expect(path(resolve("  " + name.lowercased())) == real(first))
        #expect(resolve("Tools") == nil)
        #expect(resolve("CFBundleDisplayName") == nil)
        #expect(resolve("../" + name) == nil)
        try writeApp(in: dir, localized: name)
        #expect(resolve(name) == nil)
        #expect(path(resolve(id)) == real(first))
    }

    /// An app's translated name never takes another app's filename, bundle
    /// identifier or Info.plist name: the bundle that really has it wins.
    @Test func localizedNameNeverMatchesAnotherAppsBundle() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let alpha = try writeApp(in: dir, file: "Alpha", id: "example.alpha", name: "Alpha Writer")
        try writeApp(in: dir, file: "Beta1", localized: "Alpha")
        try writeApp(in: dir, file: "Beta2", localized: "example.alpha")
        try writeApp(in: dir, file: "Beta3", localized: "Alpha Writer")
        for query in ["Alpha", "alpha.app", "example.alpha", "EXAMPLE.ALPHA", "Alpha Writer"] {
            #expect(path(ApplicationNames.installed(query, directories: [dir.path])) == real(alpha), "\(query)")
        }
        #expect(ApplicationNames.match("example.alpha", url: alpha) == .identity)
        #expect(ApplicationNames.match("example.alpha", url: dir.appendingPathComponent("Beta2.app")) == .localized)
    }

    /// Two apps with the same identity are ambiguous even when a third has
    /// that name as a translation: nothing is opened.
    @Test func ambiguousIdentityIsRefusedNotHandedToATranslation() throws {
        let one = tempDir(), two = tempDir()
        defer { [one, two].forEach { try? FileManager.default.removeItem(at: $0) } }
        try writeApp(in: one, file: "Gamma")
        try writeApp(in: two, file: "Gamma")
        try writeApp(in: one, file: "Delta", localized: "Gamma")
        #expect(ApplicationNames.installed("Gamma", directories: [one.path, two.path]) == nil)
    }

    @Test func openingByLocalizedNameResolvesAndOpensTheApp() throws {
        let dir = tempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let other = try writeApp(in: dir, file: "Other", id: "example.other", localized: "Autre")
        for mode in InputMode.allCases {
            let ex = Executor(mode: mode, poster: RecordingPoster())
            ex.resolveOpen = { ApplicationNames.installed($0, directories: [dir.path]) }
            var opened: [OpenTarget] = []
            ex.performOpen = { target, _ in opened.append(target); return nil }
            ex.runningPID = { _ in nil }
            #expect(ex.open("Autre").ok)
            #expect(opened.map(path) == [real(other)])
        }
    }
}
