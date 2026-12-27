import Foundation
import Testing
@testable import FreefallCore

@Suite struct StarDiveNamingGuardTests {
    private static let bannedToken = "sky" + "dive"

    private static var repoRoot: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent() // FreefallCoreTests
            .deletingLastPathComponent() // Tests
            .deletingLastPathComponent() // app
            .deletingLastPathComponent() // repo root
    }

    private static func scanFiles() -> [URL] {
        let root = repoRoot
        let targets = [
            root.appendingPathComponent("app/Sources"),
            root.appendingPathComponent("app/Tests"),
            root.appendingPathComponent("clients"),
            root.appendingPathComponent("protocol/freefall-protocol.v1.json"),
        ]
        let exts: Set<String> = ["swift", "rs", "ts", "js", "cjs", "json", "toml", "html", "css", "md"]
        let fm = FileManager.default
        var results: [URL] = []
        for target in targets {
            var isDir: ObjCBool = false
            guard fm.fileExists(atPath: target.path, isDirectory: &isDir) else { continue }
            if !isDir.boolValue {
                results.append(target)
                continue
            }
            guard let enumerator = fm.enumerator(
                at: target,
                includingPropertiesForKeys: [.isRegularFileKey],
                options: [.skipsHiddenFiles]
            ) else { continue }
            for case let url as URL in enumerator {
                let rel = url.path.replacingOccurrences(of: root.path + "/", with: "")
                if rel.contains("/.build/") || rel.contains("/target/") || rel.contains("/node_modules/") {
                    continue
                }
                if (try? url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true,
                   exts.contains(url.pathExtension.lowercased()) {
                    results.append(url)
                }
            }
        }
        return results.sorted { $0.path < $1.path }
    }

    @Test func noLegacyNameInClientAndProtocolPaths() {
        let rootPrefix = Self.repoRoot.path + "/"
        let bad = Self.scanFiles()
            .map { $0.path.replacingOccurrences(of: rootPrefix, with: "") }
            .filter { $0.localizedCaseInsensitiveContains(Self.bannedToken) }
        #expect(bad.isEmpty, "Legacy name found in client/protocol paths: \(bad.prefix(20))")
    }

    @Test func noLegacyNameInClientAndProtocolContents() throws {
        let rootPrefix = Self.repoRoot.path + "/"
        var leaks: [String] = []
        for url in Self.scanFiles() {
            let rel = url.path.replacingOccurrences(of: rootPrefix, with: "")
            let text = try String(contentsOf: url, encoding: .utf8)
            for (idx, line) in text.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
                if line.localizedCaseInsensitiveContains(Self.bannedToken) {
                    leaks.append("\(rel):\(idx + 1): \(line.trimmingCharacters(in: .whitespaces).prefix(120))")
                }
            }
        }
        #expect(leaks.isEmpty, "Found \(leaks.count) legacy-name hits, first 20:\n\(leaks.prefix(20).joined(separator: "\n"))")
    }
}
