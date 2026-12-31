import Foundation

/// An app, plain folder, web link or mail draft.
///
/// Pure: the file system is injected, so tests need no real apps. Paths
/// resolve only to existing plain folders (never a file, a package or a
/// program); names resolve to a well-known home folder ("downloads",
/// "desktop") or to `<name>.app` in the usual application folders,
/// case-insensitively. The client opens folders in Finder and apps with
/// NSWorkspace; nothing here launches anything.
public enum OpenTarget: Equatable, Sendable {
    case folder(path: String)
    case app(path: String)
    case link(url: URL, browser: URL?)

    public enum LinkError: String, Error {
        case scheme = "open_scheme_refused"
        case invalid = "open_invalid_url"
    }

    /// A refused scheme never falls through to an application lookup.
    public static func linkURL(_ name: String) throws -> URL? {
        let text = name.trimmingCharacters(in: .whitespaces)
        // Single-letter Windows drive paths (e.g. `C:\Fixtures\Demo\Desktop`) are local paths, not URL schemes.
        if text.range(of: #"^[a-zA-Z]:[\\/]"#, options: .regularExpression) != nil { return nil }
        guard text.range(of: #"^[a-zA-Z][a-zA-Z0-9+.-]*:"#, options: .regularExpression) != nil else { return nil }
        let scheme = text.prefix { $0 != ":" }.lowercased()
        guard ["http", "https", "mailto"].contains(scheme) else { throw LinkError.scheme }
        guard text.count <= 200, !text.contains("\\"),
              let decoded = text.removingPercentEncoding,
              decoded.rangeOfCharacter(from: .controlCharacters) == nil,
              let url = URL(string: text, encodingInvalidCharacters: false),
              let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.user == nil, parts.password == nil else { throw LinkError.invalid }
        if scheme == "mailto" {
            guard parts.host == nil, parts.fragment == nil,
                  parts.percentEncodedPath.range(of: #"^[^@/:,;?&%]+@[\w.-]+$"#, options: .regularExpression) != nil,
                  (parts.queryItems ?? []).allSatisfy({ ["subject", "body"].contains($0.name.lowercased()) && $0.value != nil })
            else { throw LinkError.invalid }
        } else {
            guard let host = parts.percentEncodedHost, !host.isEmpty,
                  !host.contains("%") || matchesLiteralACEHost(text, parts),
                  parts.port.map({ (1...65535).contains($0) }) ?? true else { throw LinkError.invalid }
        }
        return url
    }

    /// Foundation can percent-encode a decoded IDN even when the input
    /// contains only ASCII. Require the exact source host to round-trip.
    private static func matchesLiteralACEHost(_ text: String, _ parts: URLComponents) -> Bool {
        guard let source = parts.string, source.utf8.elementsEqual(text.utf8),
              let range = parts.rangeOfHost, let encoded = parts.encodedHost,
              source[range].utf8.elementsEqual(encoded.utf8),
              encoded.utf8.allSatisfy({ $0 < 128 }), !encoded.contains("%"),
              let decoded = parts.host else { return false }

        // A trailing colon without a port also produces nil in URLComponents.
        let prefix = source[..<range.lowerBound].lowercased()
        guard prefix == "https://" || prefix == "http://",
              !source[range.upperBound...].hasPrefix(":") || parts.port != nil else { return false }
        let labels = encoded.lowercased().split(separator: ".", omittingEmptySubsequences: false)
        let names = decoded.split(separator: ".", omittingEmptySubsequences: false)
        guard labels.count == names.count else { return false }
        var international = false
        for (label, name) in zip(labels, names) {
            guard label.range(of: #"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"#, options: .regularExpression) != nil
            else { return false }
            if label.hasPrefix("xn--") {
                guard name.unicodeScalars.contains(where: { !$0.isASCII }) else { return false }
                international = true
            }
        }
        var check = URLComponents()
        check.host = decoded
        return international && check.encodedHost?.lowercased() == encoded.lowercased()
    }

    /// System-level default-browser queries (CAP-OPEN-01 / R-OPEN-01), matched
    /// case-insensitively after trimming whitespace across macOS and Windows.
    public static let defaultBrowserQueries: Set<String> = [
        "浏览器", "browser", "默认浏览器", "系统默认浏览器", "default browser",
    ]

    public static func isDefaultBrowserQuery(_ name: String) -> Bool {
        defaultBrowserQueries.contains(name.trimmingCharacters(in: .whitespaces).lowercased())
    }

    public static func resolveDefaultBrowser(
        _ name: String,
        defaultHandler: (URL) -> URL?
    ) -> OpenTarget? {
        guard isDefaultBrowserQuery(name) else { return nil }
        for probe in ["https://example.com", "http://example.com"] {
            if let probeURL = URL(string: probe),
               let appURL = defaultHandler(probeURL),
               appURL.isFileURL,
               !appURL.path.isEmpty {
                return .app(path: appURL.path)
            }
        }
        return nil
    }

    /// Spoken folder names -> path under the home folder ("" = home itself),
    /// or an absolute path. Includes localized aliases symmetric with Windows (CAP-OPEN-01).
    public static let folders: [String: String] = [
        "home": "", "home folder": "", "主目录": "", "用户目录": "",
        "desktop": "Desktop", "桌面": "Desktop",
        "documents": "Documents", "文档": "Documents",
        "downloads": "Downloads", "下载": "Downloads",
        "pictures": "Pictures", "图片": "Pictures",
        "music": "Music", "音乐": "Music",
        "movies": "Movies", "videos": "Movies", "视频": "Movies",
        "public": "Public", "公共": "Public",
        "applications": "/Applications",
    ]

    public static func appDirectories(home: String) -> [String] {
        ["/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
         home + "/Applications"]
    }

    /// - Parameters:
    ///   - isFolder: true when `path` is an existing plain folder (not a package).
    ///   - list: the entry names of a directory.
    public static func resolve(_ name: String, home: String, isFolder: (String) -> Bool,
                               list: (String) -> [String]) -> OpenTarget? {
        let n = name.trimmingCharacters(in: .whitespaces)
        guard !n.isEmpty, !n.contains("\0") else { return nil }
        if n.hasPrefix("/") || n == "~" || n.hasPrefix("~/") {
            let raw = n.hasPrefix("~") ? home + n.dropFirst() : n
            let path = (raw as NSString).standardizingPath
            return isFolder(path) ? .folder(path: path) : nil
        }
        let low = n.lowercased()
        if let sub = folders[low] {
            let path = sub.hasPrefix("/") ? sub : sub.isEmpty ? home : home + "/" + sub
            if isFolder(path) { return .folder(path: path) }
        }
        guard !n.contains("/") else { return nil }
        let want = low.hasSuffix(".app") ? low : low + ".app"
        for dir in appDirectories(home: home) {
            if let hit = list(dir).first(where: { $0.lowercased() == want }) { return .app(path: dir + "/" + hit) }
        }
        return nil
    }
}
