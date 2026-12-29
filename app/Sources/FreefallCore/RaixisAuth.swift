import Foundation

/// Pure logic and data types for Raixis account authentication (`raixis:*` provider).
/// Raixis account authentication is used exclusively by official releases.
public enum RaixisAccount {
    public static let providerName = "Raixis"
    public static let testGateway = Bundle.main.object(forInfoDictionaryKey: "StarDiveTestGateway") as? Bool == true
    public static let jevPreference = testGateway ? "raixisTestJevAvailable" : "raixisJevAvailable"
    public static let defaultModel = "doubao-seed-2-2-turbo"
    public static func defaultRechargeURL(testGateway: Bool = testGateway) -> URL {
        let host = testGateway ? "test.raixis.com" : "www.raixis.com"
        return URL(string: "https://\(host)/recharge?tab=credits&from=stardive")!
    }

    public static let rechargeURL = defaultRechargeURL()

    /// Compatibility for callers checking the running bundle.
    public static let officialRaixisOnly = isRaixisOnly()

    /// True when `edition` restricts the UI strictly to Raixis account sign-in.
    public static func isRaixisOnly(edition: AppEdition = .current) -> Bool {
        edition == .official
    }

    public struct OnboardingUnlock: Equatable, Sendable {
        public let status: String
        public let totalUnlockable: Int
        public let unlockedCredits: Int
        public let remainingCredits: Int
        public let unlockedStage: Int
        public let totalStages: Int
        public let activeDays: Int
        public let totalValidCalls: Int
        public let nextStage: Int?
        public let nextRewardCredits: Int
        public let nextRequirement: String?
        public let expiresAt: String?

        public init(
            status: String,
            totalUnlockable: Int = 0,
            unlockedCredits: Int = 0,
            remainingCredits: Int = 0,
            unlockedStage: Int = 0,
            totalStages: Int = 4,
            activeDays: Int = 0,
            totalValidCalls: Int = 0,
            nextStage: Int? = nil,
            nextRewardCredits: Int = 0,
            nextRequirement: String? = nil,
            expiresAt: String? = nil
        ) {
            self.status = status
            self.totalUnlockable = totalUnlockable
            self.unlockedCredits = unlockedCredits
            self.remainingCredits = remainingCredits
            self.unlockedStage = unlockedStage
            self.totalStages = totalStages
            self.activeDays = activeDays
            self.totalValidCalls = totalValidCalls
            self.nextStage = nextStage
            self.nextRewardCredits = nextRewardCredits
            self.nextRequirement = nextRequirement
            self.expiresAt = expiresAt
        }

        public var isActive: Bool { status == "active" && remainingCredits > 0 }
    }

    public struct Profile: Equatable, Sendable {
        public let email: String
        public let displayName: String
        public let credits: Int
        public let creditDebt: Int
        public let creditsExact: Double
        public let creditDebtExact: Double
        public let rechargeURL: URL
        public let jevAvailable: Bool
        public let realtimeAvailable: Bool
        public let stardiveAvailable: Bool
        public let timedCredits: Int
        public let timedCreditsExpiresAt: String?
        public let onboardingUnlock: OnboardingUnlock?

        public init(email: String, displayName: String, credits: Int, creditDebt: Int = 0,
                    creditsExact: Double? = nil, creditDebtExact: Double? = nil,
                    rechargeURL: URL = RaixisAccount.rechargeURL, jevAvailable: Bool = false,
                    realtimeAvailable: Bool = false, stardiveAvailable: Bool = false,
                    timedCredits: Int = 0, timedCreditsExpiresAt: String? = nil,
                    onboardingUnlock: OnboardingUnlock? = nil) {
            self.email = email
            self.displayName = displayName
            self.credits = credits
            self.creditDebt = creditDebt
            self.creditsExact = creditsExact ?? Double(credits)
            self.creditDebtExact = creditDebtExact ?? Double(creditDebt)
            self.rechargeURL = rechargeURL
            self.jevAvailable = jevAvailable
            self.realtimeAvailable = realtimeAvailable
            self.stardiveAvailable = stardiveAvailable
            self.timedCredits = timedCredits
            self.timedCreditsExpiresAt = timedCreditsExpiresAt
            self.onboardingUnlock = onboardingUnlock
        }

        public var hasCreditDebt: Bool { creditDebtExact > 0 }
        public var hasLowCredits: Bool { creditDebtExact > 0 || creditsExact <= 0 }
        public var formattedCredits: String { Self.formatAmount(creditsExact) }
        public var formattedCreditDebt: String { Self.formatAmount(creditDebtExact) }

        public static func formatAmount(_ value: Double) -> String {
            guard value.isFinite else { return "0" }
            if value == value.rounded(.towardZero), let exact = Int(exactly: value) {
                return "\(exact)"
            }
            var text = String(format: "%.4f", value)
            while text.contains(".") && text.last == "0" { text.removeLast() }
            if text.last == "." { text.removeLast() }
            return text
        }

        public var label: String {
            let name = displayName.trimmingCharacters(in: .whitespacesAndNewlines)
            if !name.isEmpty { return name }
            let mail = email.trimmingCharacters(in: .whitespacesAndNewlines)
            if !mail.isEmpty { return mail }
            return RaixisAccount.providerName
        }

        private struct NumberLike: Decodable {
            let intValue: Int
            let doubleValue: Double
            init(from decoder: Decoder) throws {
                let c = try decoder.singleValueContainer()
                if let i = try? c.decode(Int.self) {
                    intValue = i
                    doubleValue = Double(i)
                } else if let d = try? c.decode(Double.self), d.isFinite,
                          let exact = Int(exactly: d.rounded(.towardZero)) {
                    intValue = exact
                    doubleValue = d
                } else if let s = try? c.decode(String.self),
                          let d = Double(s.trimmingCharacters(in: .whitespacesAndNewlines)),
                          d.isFinite,
                          let exact = Int(exactly: d.rounded(.towardZero)) {
                    intValue = exact
                    doubleValue = d
                } else {
                    throw DecodingError.typeMismatch(Double.self, .init(codingPath: decoder.codingPath, debugDescription: "expected finite numeric value"))
                }
            }
        }

        private struct IntLike: Decodable {
            let value: Int
            init(from decoder: Decoder) throws {
                let c = try decoder.singleValueContainer()
                if let i = try? c.decode(Int.self) {
                    value = i
                } else if let d = try? c.decode(Double.self), d.isFinite,
                          let exact = Int(exactly: d.rounded(.towardZero)) {
                    value = exact
                } else if let s = try? c.decode(String.self),
                          let d = Double(s.trimmingCharacters(in: .whitespacesAndNewlines)),
                          d.isFinite,
                          let exact = Int(exactly: d.rounded(.towardZero)) {
                    value = exact
                } else {
                    throw DecodingError.typeMismatch(Int.self, .init(codingPath: decoder.codingPath, debugDescription: "expected integer-representable number"))
                }
            }
        }

        // Optional capability fields can be malformed without invalidating a login.
        private struct Capability<T: Decodable>: Decodable {
            let value: T?
            init(from decoder: Decoder) { value = try? T(from: decoder) }
        }

        private struct RawOnboardingUnlock: Decodable {
            let status: String?
            let total_unlockable: IntLike?
            let unlocked_credits: IntLike?
            let remaining_credits: IntLike?
            let unlocked_stage: IntLike?
            let total_stages: IntLike?
            let active_days: IntLike?
            let total_valid_calls: IntLike?
            let next_stage: IntLike?
            let next_reward_credits: IntLike?
            let next_requirement: String?
            let expires_at: String?
        }

        private struct RawProfile: Decodable {
            let ok: Bool?
            let authenticated: Bool?
            let logged_in: Bool?
            let email: String?
            let display_name: String?
            let credits: NumberLike?
            let credit_debt: NumberLike?
            let recharge_url: String?
            let jev_available: Bool?
            let realtime_available: Capability<Bool>?
            let realtime_models: Capability<[String]>?
            let timed_credits: Capability<IntLike>?
            let timed_credits_expires_at: Capability<String>?
            let onboarding_unlock: Capability<RawOnboardingUnlock>?
        }

        /// Parse JSON printed by `stardive whoami --json` or `stardive login --json`.
        /// Requires `ok == true` and (`authenticated == true` or `logged_in == true`).
        public static func parse(_ data: Data) -> Profile? {
            guard !data.isEmpty,
                  let raw = try? JSONDecoder().decode(RawProfile.self, from: data),
                  raw.ok == true,
                  raw.authenticated == true || raw.logged_in == true
            else { return nil }
            let email = (raw.email ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let displayName = (raw.display_name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let credits = raw.credits?.intValue ?? 0
            let creditDebt = raw.credit_debt?.intValue ?? 0
            let creditsExact = raw.credits?.doubleValue ?? 0
            let creditDebtExact = raw.credit_debt?.doubleValue ?? 0
            let url = RaixisAccount.validatedRechargeURL(raw.recharge_url)
            let timedCredits = max(0, raw.timed_credits?.value?.value ?? 0)
            let timedExpires = raw.timed_credits_expires_at?.value?.trimmingCharacters(in: .whitespacesAndNewlines)
            let timedCreditsExpiresAt = (timedExpires?.isEmpty == false) ? timedExpires : nil
            let onboardingUnlock: OnboardingUnlock? = {
                guard let u = raw.onboarding_unlock?.value,
                      let status = u.status?.trimmingCharacters(in: .whitespacesAndNewlines),
                      !status.isEmpty
                else { return nil }
                let req = u.next_requirement?.trimmingCharacters(in: .whitespacesAndNewlines)
                let exp = u.expires_at?.trimmingCharacters(in: .whitespacesAndNewlines)
                return OnboardingUnlock(
                    status: status,
                    totalUnlockable: max(0, u.total_unlockable?.value ?? 0),
                    unlockedCredits: max(0, u.unlocked_credits?.value ?? 0),
                    remainingCredits: max(0, u.remaining_credits?.value ?? 0),
                    unlockedStage: max(0, u.unlocked_stage?.value ?? 0),
                    totalStages: max(1, u.total_stages?.value ?? 4),
                    activeDays: max(0, u.active_days?.value ?? 0),
                    totalValidCalls: max(0, u.total_valid_calls?.value ?? 0),
                    nextStage: u.next_stage?.value,
                    nextRewardCredits: max(0, u.next_reward_credits?.value ?? 0),
                    nextRequirement: (req?.isEmpty == false) ? req : nil,
                    expiresAt: (exp?.isEmpty == false) ? exp : nil
                )
            }()
            return Profile(email: email, displayName: displayName, credits: credits, creditDebt: creditDebt,
                           creditsExact: creditsExact, creditDebtExact: creditDebtExact, rechargeURL: url,
                           jevAvailable: raw.jev_available == true, realtimeAvailable: raw.realtime_available?.value == true,
                           stardiveAvailable: raw.realtime_models?.value?.contains(LiveProviders.stardiveModel) == true,
                           timedCredits: timedCredits, timedCreditsExpiresAt: timedCreditsExpiresAt,
                           onboardingUnlock: onboardingUnlock)
        }
    }

    public enum Status: Equatable, Sendable {
        case unchecked
        case signedOut
        case signingIn
        case signedIn(Profile)
        case failed(String)

        public var realtimeProvider: String? {
            guard case .signedIn(let profile) = self else { return nil }
            if profile.stardiveAvailable { return LiveProviders.raixisStarDive }
            return profile.realtimeAvailable ? LiveProviders.raixisRealtime : nil
        }

        public var isSignedIn: Bool {
            if case .signedIn = self { return true }
            return false
        }
    }

    /// Only allow `https://` URLs on `raixis.com` or `*.raixis.com` without embedded credentials,
    /// percent-encoded host characters, invalid DNS labels, or non-443 ports.
    public static func validatedRechargeURL(
        _ raw: String?,
        fallback customFallback: URL? = nil,
        testGateway: Bool = testGateway
    ) -> URL {
        let fallback = customFallback ?? defaultRechargeURL(testGateway: testGateway)
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              components.scheme?.lowercased() == "https",
              components.user == nil, components.password == nil,
              components.port == nil || components.port == 443,
              let rawHost = components.host, !rawHost.isEmpty,
              let encodedHost = components.percentEncodedHost,
              encodedHost == rawHost,
              !encodedHost.contains("%")
        else { return fallback }
        let stripped = rawHost.hasSuffix(".") ? String(rawHost.dropLast()) : rawHost
        guard !stripped.isEmpty, !stripped.hasPrefix("."), !stripped.contains("..") else { return fallback }
        let host = stripped.lowercased()
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        let validLabels = !labels.isEmpty && labels.allSatisfy { label in
            guard !label.isEmpty, !label.hasPrefix("-"), !label.hasSuffix("-") else { return false }
            return label.unicodeScalars.allSatisfy { s in
                (s.value >= 0x61 && s.value <= 0x7A)
                    || (s.value >= 0x30 && s.value <= 0x39)
                    || s.value == 0x2D
            }
        }
        guard validLabels,
              host == "raixis.com" || host.hasSuffix(".raixis.com"),
              let url = components.url
        else { return fallback }
        return url
    }

    private struct RawRechargeURL: Decodable {
        let ok: Bool?
        let url: String?
    }

    /// Parses `stardive recharge-url --json` and validates its host against the Raixis allowlist.
    public static func parseRechargeURL(
        _ data: Data,
        fallback: URL = rechargeURL,
        testGateway: Bool = testGateway
    ) -> URL {
        guard !data.isEmpty,
              let raw = try? JSONDecoder().decode(RawRechargeURL.self, from: data),
              raw.ok != false
        else { return fallback }
        return validatedRechargeURL(raw.url, fallback: fallback, testGateway: testGateway)
    }

    private struct RawLogout: Decodable {
        let ok: Bool?
        let logged_out: Bool?
    }

    /// True when `stardive logout --json` reported a completed local sign-out.
    public static func parseLogoutSucceeded(_ data: Data) -> Bool {
        guard !data.isEmpty,
              let raw = try? JSONDecoder().decode(RawLogout.self, from: data)
        else { return false }
        return raw.ok == true && raw.logged_out == true
    }

    /// Clean subprocess environment for `stardive login/whoami/logout --json`:
    /// symmetric with `BrainLaunch.childEnvironment` for `raixis:` so UI account
    /// status and the launched brain always read the same Keychain session and
    /// default API endpoint (never overridden by shell `RAIXIS_ACCESS_TOKEN`,
    /// `STARDIVE_RAIXIS_*`, `SEEDDIVE_RAIXIS_*`, or inherited API keys).
    public static func cliEnvironment(base: [String: String]) -> [String: String] {
        var env = BrainLaunch.childEnvironment(
            base: base,
            keys: [:],
            providerSpec: BrainLaunch.spec(provider: providerName, model: defaultModel, edition: .official),
            edition: .official
        )
        env.removeValue(forKey: "FREEFALL_EXIT_WITH_APP")
        env.removeValue(forKey: "FREEFALL_APP_KEYS")
        env.removeValue(forKey: BrainLaunch.secretsStdinEnv)
        env.removeValue(forKey: BrainLaunch.keychainOwnerEnv)
        return env
    }

    private struct RawError: Decodable {
        let error: String?
    }

    /// Extract a redacted, human-readable error message from failed CLI JSON or plain output.
    public static func parseError(_ data: Data) -> String? {
        guard !data.isEmpty else { return nil }
        if let raw = try? JSONDecoder().decode(RawError.self, from: data),
           let msg = raw.error?.trimmingCharacters(in: .whitespacesAndNewlines), !msg.isEmpty {
            return BrainLaunch.redact(msg, secrets: [])
        }
        let text = String(decoding: data, as: UTF8.self)
        let lines = text.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard let last = lines.last else { return nil }
        return BrainLaunch.redact(String(last.prefix(240)), secrets: [])
    }

    /// True when a `whoami` error indicates there is no active Raixis sign-in yet.
    public static func isNotSignedInError(_ message: String?) -> Bool {
        guard let lower = message?.lowercased() else { return false }
        return lower.contains("not signed in") || lower.contains("signed out") || lower.contains("session expired")
    }

    /// Providers shown in the app UI: Raixis only in official builds; BYOK / local providers only in source builds.
    public static func visibleProviders(edition: AppEdition = .current) -> [BrainLaunch.Provider] {
        if isRaixisOnly(edition: edition) {
            return [BrainLaunch.provider(named: providerName, edition: .official)]
        }
        return BrainLaunch.providers(for: edition)
    }

    /// Open-source providers (empty in Raixis-only official builds; excludes Raixis).
    public static func openSourceProviders(edition: AppEdition = .current) -> [BrainLaunch.Provider] {
        if isRaixisOnly(edition: edition) { return [] }
        return BrainLaunch.providers(for: edition)
    }
}
