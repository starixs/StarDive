import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// `FreefallApp --render-onboarding DIR`: every onboarding screen to PNG with
/// SwiftUI's ImageRenderer, light and dark, at 2x. Needs no visible screen,
/// no window server capture, no brain, no microphone. A throwaway Keychain
/// service is used so no real key is read, and settings live in a throwaway suite.
@MainActor
enum OnboardingRender {
    struct Shot {
        let name: String
        let step: OnboardingStep
        /// Accessibility, Screen Recording, Microphone; nil = this Mac's real state.
        var grants: [Bool]? = [true, false, false]
        /// The speech installer as shown (no brain is asked).
        var speech: SpeechInstall = OnboardingRender.speech()
        var keyCheck: KeyCheckPhase = .idle
        var manualOpen: Bool?
        var setup: (AppState) -> Void = { _ in }
    }

    /// `--shot onboarding-<name>`; the old seven-page names still work.
    nonisolated static func step(named n: String) -> OnboardingStep {
        switch n {
        case "share": return .share
        case "permissions": return .permissions
        case "voice": return .voice
        case "modes", "try", "practice", "guide": return .practice
        default: return .agent  // "", "agent", "model"
        }
    }

    /// Fake accounts for the agent page: no CLI runs while rendering.
    static func accounts(_ signedIn: [AgentCLI]) -> [AgentCLI: AgentAccount] {
        Dictionary(uniqueKeysWithValues: AgentCLI.allCases.map { ($0, signedIn.contains($0) ? .signedIn : .missing) })
    }

    /// A fake installer state: `bundled` built-in, `ready` installed, `downloading` at `progress`.
    nonisolated static func speech(bundled: [String] = [], ready: [String] = [], downloading: String? = nil, progress: Double = 0) -> SpeechInstall {
        var s = SpeechInstall()
        for m in LocalSpeechModel.all {
            let status = ready.contains(m.id) ? "ready" : bundled.contains(m.id) ? "bundled" : "missing"
            s.status(line: "\(m.id) \(status)")
        }
        if let downloading, s.begin(downloading) { s.install(line: "progress \(progress)") }
        return s
    }

    static let shots: [Shot] = [
        Shot(name: "seed", step: .agent) { s in
            s.provider = Doubao.name
            s.model = Doubao.model
            s.doubaoLive = true
        },
        Shot(name: "1-agent", step: .agent) { s in
            s.agentAccounts = accounts([.codex, .claude, .antigravity])
            s.chatgptSignIn = .chatgpt
        },
        Shot(name: "1-agent-chatgpt", step: .agent) { s in
            s.agentAccounts = accounts([.codex, .claude])
            s.chatgptSignIn = .chatgpt
            s.provider = ChatGPTPlan.providerName
            s.model = "default"
        },
        Shot(name: "1-agent-manual", step: .agent, keyCheck: .done(.refused)) { s in
            s.agentAccounts = accounts([])
            s.provider = "Anthropic"
            s.model = BrainLaunch.provider(named: "Anthropic").defaultModel
        },
        Shot(name: "1-agent-local", step: .agent, manualOpen: true) { s in
            s.agentAccounts = accounts([.codex])
            s.chatgptSignIn = .chatgpt
            s.provider = "Local"
            s.model = "qwen4-local"
            s.localModelBaseURL = "http://127.0.0.1:18080/v1"
        },
        Shot(name: "1-agent-checking", step: .agent) { s in
            s.agentAccounts = Dictionary(uniqueKeysWithValues: AgentCLI.allCases.map { ($0, AgentAccount.checking) })
        },
        Shot(name: "1-share", step: .share),
        Shot(name: "1-share-private", step: .share) { s in s.captureMode = .app; s.privateApp = "Safari" },
        Shot(name: "2-permissions", step: .permissions),
        Shot(name: "2-permissions-none", step: .permissions, grants: [false, false, false]),
        Shot(name: "2-permissions-repair", step: .permissions, grants: [false, false, true]) {
            $0.permissionRepairs = [.accessibility: .manual, .screenRecording: .checked]
        },
        Shot(name: "2-permissions-all", step: .permissions, grants: [true, true, true]),
        Shot(name: "3-guide", step: .practice, grants: [true, true, true]) { s in
            s.provider = Bailian.name
            s.model = BrainLaunch.provider(named: Bailian.name).defaultModel
            s.liveProvider = LiveProviders.qwenDirect
        },
        Shot(name: "3-guide-ptt", step: .practice, grants: [true, true, true]) { s in
            s.provider = "OpenAI"
            s.model = "gpt-6-luna"
            s.liveProvider = LiveProviders.appDefault
            s.keyIsSaved = { $0 == "OPENAI_API_KEY" }
        },
        Shot(name: "3-guide-warning", step: .practice, grants: [false, true, true]) { s in
            s.provider = Bailian.name
            s.model = BrainLaunch.provider(named: Bailian.name).defaultModel
            s.liveProvider = LiveProviders.qwenDirect
            let permNote = tr("需要开启「辅助功能」权限，左 Shift 全局快捷键才能生效。",
                              "Grant Accessibility permission to enable Left Shift global shortcuts.")
            s.voiceShortcutNote = permNote
            s.taskShortcutNote = permNote
        },
        Shot(name: "1-offline", step: .agent) { $0.provider = "Demo" },
    ]

    /// A fresh setup for this build with no credentials and sample consent.
    static func reset(_ s: AppState) {
        s.permissionRepairs = [:]
        s.keyIsSaved = { _ in false }  // a first launch: no key saved, no Keychain read
        s.provider = s.edition == .official ? RaixisAccount.providerName : Doubao.name
        s.model = s.edition == .official ? RaixisAccount.defaultModel : Doubao.model
        s.doubaoLive = true
        s.chatgptSignIn = .missing
        s.agentAccounts = accounts([])
        s.speechModel = ""
        s.captureMode = .screen
        s.privateApp = ""
        s.mode = .drive
        s.voiceOn = false
        s.voiceEngine = .system
        s.voiceLocal = false
        s.confirmRisky = true
        s.demo = .idle
        s.voiceShortcutNote = nil
        s.taskShortcutNote = nil
        s.openShortcutNote = nil
        s.shortcutNote = nil
        s.consent = Disclosure.Consent(accepted: Set(s.recipients(includeLive: false)))
    }

    static func run(to dir: String) -> Bool {
        KeychainStore.service = "com.starixs.StarDive.onboarding-render"
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        let out = URL(fileURLWithPath: dir)
        try? FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        // Settings in a throwaway suite, removed afterwards: the user's own are never read or written.
        guard let store = UserDefaults(suiteName: suite) else { return false }
        store.removePersistentDomain(forName: suite)
        AppState.store = store
        HistoryStore.enabled = false
        defer { store.removePersistentDomain(forName: suite) }
        let state = AppState.shared
        var ok = true
        func writePNG<V: View>(_ view: V, name: String, scheme: ColorScheme) {
            let appearance = NSAppearance(named: scheme == .dark ? .darkAqua : .aqua)
            app.appearance = appearance
            let rendered = view
                .environment(\.onboardingStatic, true)
                .environment(\.colorScheme, scheme)
            let r = ImageRenderer(content: rendered)
            r.scale = 2
            var image: CGImage?
            (appearance ?? NSAppearance.currentDrawing()).performAsCurrentDrawingAppearance { image = r.cgImage }
            let file = out.appendingPathComponent("\(name)-\(scheme == .dark ? "dark" : "light").png")
            guard let image, let png = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]),
                  (try? png.write(to: file)) != nil else {
                print("failed \(file.path)")
                ok = false
                return
            }
            print(file.path)
        }
        for shot in shots {
            for scheme in [ColorScheme.light, .dark] {
                reset(state)
                if state.edition == .official && shot.step == .agent {
                    state.raixisStatus = .signedOut
                } else {
                    if shot.step != .agent { state.keyIsSaved = { $0 == Doubao.key || $0 == Bailian.key } }
                    shot.setup(state)
                    if shot.step == .practice { state.acceptDisclosure(connectIfNeeded: false) }
                }
                let view = OnboardingView(state: state, flow: .walked(to: shot.step),
                                          previewGrants: shot.grants, speechPreview: shot.speech,
                                          keyCheck: shot.keyCheck, manualOpen: shot.manualOpen)
                writePNG(view, name: shot.name, scheme: scheme)
            }
        }
        if let officialStore = UserDefaults(suiteName: suite + ".official") {
            officialStore.removePersistentDomain(forName: suite + ".official")
            defer { officialStore.removePersistentDomain(forName: suite + ".official") }
            let official = AppState(store: officialStore, edition: .official)
            official.quietSessions = true
            official.keyIsSaved = { _ in false }
            official.raixisStatus = .signedIn(.init(email: "lin@example.com", displayName: "林小满", credits: 1280))
            official.acceptDisclosure(connectIfNeeded: false)
            for scheme in [ColorScheme.light, .dark] {
                writePNG(OnboardingView(state: official, flow: .walked(to: .practice), previewGrants: [true, true, true]),
                         name: "3-guide-official", scheme: scheme)
                writePNG(OnboardingView(state: official, flow: .walked(to: .practice), previewGrants: [false, false, true]),
                         name: "3-guide-permissions", scheme: scheme)
                writePNG(OnboardingView(state: official, flow: .walked(to: .practice), previewGrants: [true, true, false]),
                         name: "3-guide-typing", scheme: scheme)
                writePNG(QuickGuideWindowView(state: official, dismiss: {}, openShortcuts: {}),
                         name: "quick-guide-window", scheme: scheme)
            }
        }
        return ok
    }

    static let suite = "com.starixs.StarDive.onboarding-render"
}
