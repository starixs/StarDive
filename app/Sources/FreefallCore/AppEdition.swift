import Foundation

/// Build edition metadata for `StarDive.app`.
///
/// Self-built open-source applications use saved keys and local models only
/// (no Raixis sign-in). Official releases are explicitly marked and use Raixis
/// account sign-in only.
public enum AppEdition: String, Equatable, Sendable {
    case openSource = "opensource"
    case official = "official"

    /// Edition written to `Info.plist` by the packaging scripts.
    public static let infoPlistKey = "StarDiveEdition"

    /// Resolves the edition marker from a bundle's `Info.plist` dictionary.
    /// SwiftPM builds have no marker. An explicit but invalid marker stays restricted.
    public static func from(infoDictionary: [String: Any]?) -> AppEdition {
        guard let marker = infoDictionary?[infoPlistKey] ?? infoDictionary?["SeedDiveEdition"] else { return .openSource }
        guard let raw = marker as? String else { return .official }
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "opensource", "open-source", "oss": return .openSource
        default: return .official
        }
    }

    /// Edition of the currently running process bundle.
    public static let current: AppEdition = from(infoDictionary: Bundle.main.infoDictionary)

    /// Official builds are Raixis-only and hide third-party subscriptions.
    public var supportsChatGPTPlan: Bool { self == .openSource }

    /// Official builds are Raixis-only and hide OpenAI planner/TTS/Realtime.
    public var supportsOpenAI: Bool { self == .openSource }

    /// Official builds are Raixis-only and do not probe local agent CLIs.
    public var supportsLocalAgentAccounts: Bool { self == .openSource }

    /// Official builds expose only Raixis; open-source builds expose BYOK / local providers only.
    public func allows(provider: BrainLaunch.Provider) -> Bool {
        self == .official ? provider.vendor == "raixis" : provider.vendor != "raixis"
    }

    /// Official builds expose only Raixis; open-source builds expose BYOK / local providers only.
    public func allows(providerName: String) -> Bool {
        let isRaixis = providerName.lowercased() == RaixisAccount.providerName.lowercased()
        return self == .official ? isRaixis : !isRaixis
    }

    /// Fallback provider when a saved provider is unavailable or retired.
    public var fallbackProvider: String {
        self == .official ? RaixisAccount.providerName : ModelChoice.defaultProvider
    }
}
