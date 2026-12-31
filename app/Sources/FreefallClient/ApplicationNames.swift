import AppKit
import Foundation
import FreefallCore

/// Exact names published by the application, including those for locales
/// other than the current user's. No substring or frontmost-app fallback.
enum ApplicationNames {
    /// The same name priority as Apps.find, but open must identify one bundle.
    /// Several processes from one app are fine. A tie between different apps
    /// must not resolve by enumeration order or fall through to a weaker match.
    protocol Running {
        var bundleIdentifier: String? { get }
        var localizedName: String? { get }
        var executableURL: URL? { get }
        var bundleURL: URL? { get }
    }

    static func running<App: Running>(_ name: String, in apps: [App],
                                      otherwise installed: () -> OpenTarget?) -> OpenTarget? {
        let q = name.lowercased()
        // A lone process without a bundle cannot decide this level. A tie still stops the search.
        func keepLooking(_ hits: [App]) -> Bool {
            hits.count <= 1 && hits.first?.bundleURL == nil
        }
        var hits = apps.filter { $0.bundleIdentifier?.lowercased() == q }
        if keepLooking(hits) { hits = apps.filter { $0.localizedName?.lowercased() == q } }
        if keepLooking(hits) { hits = apps.filter { $0.executableURL?.lastPathComponent.lowercased() == q } }
        guard let first = hits.first else {
            if let found = installed() { return found }
            if let qKey = cjkPhoneticKey(name) {
                let phoneticHits = apps.filter {
                    $0.localizedName.flatMap(cjkPhoneticKey) == qKey
                }
                if let one = phoneticHits.first,
                   let path = one.bundleURL?.path,
                   phoneticHits.dropFirst().allSatisfy({ $0.bundleURL?.path == path }) {
                    return .app(path: path)
                }
            }
            return nil
        }
        let path = first.bundleURL?.path
        guard hits.dropFirst().allSatisfy({ $0.bundleURL?.path == path }) else { return nil }
        guard let path else { return hits.count == 1 ? installed() : nil }
        return .app(path: path)
    }

    /// How a name matched a bundle. `identity`: its filename, bundle
    /// identifier, or a name in its own Info.plist. `localized`: only a
    /// translated name from one of its InfoPlist.strings. `phonetic`: CJK
    /// homophone match (diacritic-stripped Latin pinyin) used strictly as a
    /// last-resort unique fallback when exact identity and localized names miss.
    enum Match: Equatable { case identity, localized, phonetic }

    /// Normalizes a CJK query/app name (at least 2 non-space characters containing
    /// at least one CJK ideograph) to lowercase ASCII pinyin with diacritics stripped,
    /// so exact Chinese ASR homophones like "无边际" match "无边记" (Freeform).
    static func cjkPhoneticKey(_ text: String) -> String? {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let scalars = trimmed.unicodeScalars.filter { !CharacterSet.whitespacesAndNewlines.contains($0) }
        guard scalars.count >= 2 else { return nil }
        let hasCJK = scalars.contains { s in
            (0x4E00...0x9FFF).contains(s.value) || (0x3400...0x4DBF).contains(s.value)
        }
        guard hasCJK else { return nil }
        guard let latin = trimmed.applyingTransform(.toLatin, reverse: false)?
            .applyingTransform(.stripDiacritics, reverse: false) else { return nil }
        let ascii = latin.lowercased().unicodeScalars.filter {
            $0.isASCII && (CharacterSet.alphanumerics.contains($0))
        }
        let key = String(String.UnicodeScalarView(ascii))
        return key.count >= 4 ? key : nil
    }

    static func match(_ query: String, url: URL) -> Match? {
        func equal(_ candidate: String?) -> Bool {
            candidate?.caseInsensitiveCompare(query) == .orderedSame
        }
        if equal(url.lastPathComponent) || equal(url.deletingPathExtension().lastPathComponent) { return .identity }
        guard let bundle = Bundle(url: url) else { return nil }
        if equal(bundle.bundleIdentifier) { return .identity }
        let keys = ["CFBundleDisplayName", "CFBundleName"]
        if keys.contains(where: { equal(bundle.infoDictionary?[$0] as? String) }) { return .identity }
        var localizedCandidates: [String] = []
        for key in keys {
            if let raw = bundle.infoDictionary?[key] as? String, !raw.isEmpty {
                localizedCandidates.append(raw)
            }
            for tag in bundle.localizations {
                let value: String?
                if #available(macOS 15.4, *), tag != "Base" {
                    value = bundle.localizedString(forKey: key, value: nil, table: "InfoPlist",
                                                   localizations: [Locale.Language(identifier: tag)])
                } else {
                    value = bundle.url(forResource: tag, withExtension: "lproj")
                        .flatMap { Bundle(url: $0) }?.localizedString(forKey: key, value: nil, table: "InfoPlist")
                }
                if let value, value != key {
                    if equal(value) { return .localized }
                    localizedCandidates.append(value)
                }
            }
        }
        if let qKey = cjkPhoneticKey(query) {
            if localizedCandidates.contains(where: { cjkPhoneticKey($0) == qKey }) {
                return .phonetic
            }
        }
        return nil
    }

    static func matches(_ query: String, url: URL) -> Bool { match(query, url: url) != nil }

    /// Fallback when the ordinary filename and running-app lookups miss.
    /// A localized name never wins over another app's identity, and a phonetic
    /// match never wins over an exact localized or identity name. Two matches at
    /// the deciding level resolve to nothing.
    static func installed(_ name: String, directories: [String] = OpenTarget.appDirectories(
        home: FileManager.default.homeDirectoryForCurrentUser.path
    )) -> OpenTarget? {
        let fm = FileManager.default
        let query = name.trimmingCharacters(in: .whitespaces)
        guard !query.isEmpty, !query.contains("/"), !query.hasPrefix("~") else { return nil }
        var identity: [URL] = [], localized: [URL] = [], phonetic: [URL] = []
        for dir in directories {
            let urls = (try? fm.contentsOfDirectory(at: URL(fileURLWithPath: dir), includingPropertiesForKeys: nil)) ?? []
            for url in urls where url.pathExtension.lowercased() == "app" {
                switch match(query, url: url) {
                case .identity?: identity.append(url)
                case .localized?: localized.append(url)
                case .phonetic?: phonetic.append(url)
                case nil: break
                }
            }
        }
        let hits = !identity.isEmpty ? identity : (!localized.isEmpty ? localized : phonetic)
        guard hits.count == 1, let url = hits.first else { return nil }
        return .app(path: url.path)
    }
}

extension NSRunningApplication: ApplicationNames.Running {}
