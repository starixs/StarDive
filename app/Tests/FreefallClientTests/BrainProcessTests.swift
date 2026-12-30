import Darwin
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Starting the local brain the way StarDive.app does. The live tests need the
/// repo's .venv (`make app` or `scripts/install.sh --brain`) and are skipped
/// without it. They bind 127.0.0.1 only and use the scripted demo model or a
/// synthetic key with no network call.
@Suite(.serialized) struct BrainProcessTests {
    static let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        .deletingLastPathComponent().deletingLastPathComponent().path
    static let venvPython = root + "/.venv/bin/python"
    static var hasVenv: Bool { FileManager.default.isExecutableFile(atPath: venvPython) }
    static let syntheticKey = "sk-or-v1-synthetic-\(UUID().uuidString)"

    func scratchLog(_ name: String) -> URL {
        FileManager.default.temporaryDirectory.appendingPathComponent("freefall-test-\(name)-\(UUID().uuidString).log")
    }

    func freePort() -> Int {
        for _ in 0..<20 {
            let p = Int.random(in: 20000...40000)
            if !BrainProcess.listening(host: "127.0.0.1", port: p) { return p }
        }
        return 28765
    }

    /// A brain like the app's, with no key in its inherited environment, so
    /// the only way a key can reach the child is the `keys` we hand it.
    func repoBrain(_ name: String, edition: AppEdition = .current) -> BrainProcess {
        let b = BrainProcess(edition: edition)
        b.install = BrainLaunch.Install(python: Self.venvPython, root: Self.root)
        b.logURL = scratchLog(name)
        b.baseEnvironment = ProcessInfo.processInfo.environment.filter { !$0.key.hasSuffix("_API_KEY") }
        return b
    }

    /// `ensure` calls back on the main queue; wait for it from any thread.
    func ensure(_ b: BrainProcess, url: String, spec: String, arguments: [String]? = nil,
                keys: @escaping () -> [String: String]) -> BrainProcess.Outcome {
        let extra = arguments ?? (spec == "fake:demo" ? ["--self-test"] : [])
        let lock = NSLock()
        var out: BrainProcess.Outcome?
        b.ensure(brainURL: url, providerSpec: spec, arguments: extra, keys: keys) { o in lock.withLock { out = o } }
        let deadline = Date().addingTimeInterval(30)
        while lock.withLock({ out }) == nil, Date() < deadline {
            if Thread.isMainThread { RunLoop.main.run(until: Date().addingTimeInterval(0.05)) } else { Thread.sleep(forTimeInterval: 0.02) }
        }
        return lock.withLock { out } ?? .failed("timeout")
    }

    func ensure(_ b: BrainProcess, port: Int, spec: String, arguments: [String]? = nil,
                keys: @escaping () -> [String: String]) -> BrainProcess.Outcome {
        ensure(b, url: "ws://127.0.0.1:\(port)/v1/session", spec: spec, arguments: arguments, keys: keys)
    }

    /// argv of a running process (KERN_PROCARGS2), what `ps` shows.
    func arguments(of pid: pid_t) -> [String] {
        var mib = [CTL_KERN, KERN_PROCARGS2, pid]
        var size = 0
        guard sysctl(&mib, 3, nil, &size, nil, 0) == 0 else { return [] }
        var buf = [UInt8](repeating: 0, count: size)
        guard sysctl(&mib, 3, &buf, &size, nil, 0) == 0, size > 4 else { return [] }
        let argc = Int(buf.withUnsafeBytes { $0.load(as: Int32.self) })
        let parts = buf[4..<size].split(separator: 0, omittingEmptySubsequences: true).map { String(decoding: $0, as: UTF8.self) }
        return Array(parts.dropFirst().prefix(argc))  // drop the exec path
    }

    /// A TCP listener standing in for a brain someone else started.
    func foreignListener(port: Int) -> Int32 {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        var yes: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(port).bigEndian)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        _ = withUnsafePointer(to: &addr) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) } }
        listen(fd, 4)
        return fd
    }

    @Test func notInstalledSaysWhatToRun() {
        let b = BrainProcess()
        b.install = BrainLaunch.Install(python: "/nonexistent/python", root: "/nonexistent")
        b.bundlePath = "/nonexistent/app/build/StarDive.app"
        b.logURL = scratchLog("missing")
        #expect(b.start(host: "127.0.0.1", port: freePort(), providerSpec: "fake:demo", keys: [:])
            == .failed(BrainLaunch.notInstalledMessage))
        #expect(!b.running)
    }

    @Test func brainThatExitsIsExplained() {
        let b = BrainProcess()
        b.install = BrainLaunch.Install(python: "/usr/bin/false")
        b.bundlePath = "/nonexistent/app/build/StarDive.app"
        b.logURL = scratchLog("exits")
        b.startTimeout = 5
        guard case .failed(let why) = b.start(host: "127.0.0.1", port: freePort(), providerSpec: "fake:demo", keys: [:]) else {
            Issue.record("expected a failure")
            return
        }
        #expect(why.contains("brain.log") || why.hasPrefix("The brain stopped"))
        #expect(!b.running)
    }

    @Test func userRunBrainGetsNoKeys() {
        let b = BrainProcess()
        b.isFreefallBrain = { _, _ in true }  // a StarDive brain someone else started
        b.logURL = scratchLog("foreign")
        let port = freePort()
        let fd = foreignListener(port: port)
        defer { close(fd) }
        var asked = false
        #expect(ensure(b, port: port, spec: "openrouter:x/y", keys: { asked = true; return ["OPENROUTER_API_KEY": Self.syntheticKey] })
            == .alreadyRunning)
        #expect(!asked, "the Keychain must not even be read for a brain we did not start")
        #expect(!b.running && b.process == nil)
        // A remote brain: same.
        #expect(ensure(b, url: "wss://brain.example.com/v1/session", spec: "openrouter:x/y",
                       keys: { asked = true; return [:] }) == .alreadyRunning)
        #expect(!asked && b.process == nil)
    }

    // MARK: Only a real StarDive brain on the port

    /// A port whose next one is free too, for the moved-brain tests.
    func freePortPair() -> Int {
        for _ in 0..<40 {
            let p = Int.random(in: 20000...40000)
            if !BrainProcess.listening(host: "127.0.0.1", port: p), !BrainProcess.listening(host: "127.0.0.1", port: p + 1) {
                return p
            }
        }
        return 28765
    }

    @Test func theNextFreePortIsTheFirstFreeOneAfterTheURLsPort() {
        #expect(BrainProcess.nextFreePort(after: 8765, count: 10) { _ in true } == 8766)
        #expect(BrainProcess.nextFreePort(after: 8765, count: 10) { $0 >= 8770 } == 8770)
        #expect(BrainProcess.nextFreePort(after: 8765, count: 10) { $0 == 8776 } == nil, "never past the tenth")
        #expect(BrainProcess.nextFreePort(after: 65535, count: 10) { _ in true } == nil)
        #expect(BrainProcess.fallbackPorts == 10)
        let why = BrainLaunch.portsTakenMessage(port: 8765, count: 10)
        #expect(why.contains(tr("端口 8765 和之后的 10 个端口", "Port 8765 and the next 10")))
        #expect(why.contains("lsof -nP -iTCP:8765"))
        #expect(why.contains(tr("设置 → 高级与关于 → 运行服务", "Settings > Advanced & About > Desktop service")))
    }

    @Test func occupiedPortsStopAtTheHighestPort() {
        let limit = BrainProcess.fallbackPorts
        let last = BrainLaunch.portsTakenMessage(port: 65535, count: limit)
        #expect(last.contains(tr("端口 65535 已被占用", "Port 65535 is in use")))
        let range = BrainLaunch.portsTakenMessage(port: 65533, count: limit)
        #expect(range.contains(tr("端口 65533 至 65535 均已被占用", "Ports 65533 through 65535 are in use")))
        #expect(range.contains("lsof -nP -iTCP:65533") && range.contains(BrainLaunch.serviceSettingsPath))
    }

    @Test func aPlainListenerOrNothingIsNotAFreefallBrain() {
        let port = freePort()
        #expect(!BrainProcess.probe(host: "127.0.0.1", port: port), "nothing listens")
        let fd = foreignListener(port: port)
        defer { close(fd) }
        let start = Date()
        #expect(!BrainProcess.probe(host: "127.0.0.1", port: port), "accepts TCP, never answers the WebSocket")
        #expect(Date().timeIntervalSince(start) < 2.5, "the check is capped")
    }

    @Test func anotherProgramOnThePortIsNotUsedAndAllPortsTakenSaysSo() {
        let b = BrainProcess()
        b.logURL = scratchLog("taken")
        b.install = BrainLaunch.Install(python: "/nonexistent/python", root: "/nonexistent")
        b.bundlePath = "/nonexistent/app/build/StarDive.app"
        b.isFreefallBrain = { _, _ in false }
        let port = freePortPair()
        let fd = foreignListener(port: port)
        defer { close(fd) }
        // Not a StarDive brain: never .alreadyRunning; ours is started next to
        // it (here the brain is not installed, so the start says so).
        #expect(ensure(b, port: port, spec: "fake:demo", keys: { [:] }) == .failed(BrainLaunch.notInstalledMessage))
        #expect(b.lastCommand == nil)
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func aProgramOnThePortMovesOurBrainToTheNextPort() throws {
        let b = repoBrain("moved")
        let port = freePortPair()
        let fd = foreignListener(port: port)  // Docker Desktop on the brain's port (public #1048)
        defer { close(fd) }
        var asked = 0
        let url = "ws://127.0.0.1:\(port)/v1/session"
        #expect(ensure(b, url: url, spec: "fake:demo", keys: { asked += 1; return [:] }) == .started, "log: \(b.logTail())")
        #expect(b.listeningPort == port + 1)
        #expect(asked == 1, "our own brain gets its keys")
        // The session goes to where our brain listens, with our proof.
        let asked8765 = try #require(URL(string: url))
        let own = try #require(b.ownerConnection(for: asked8765))
        #expect(own.url.absoluteString == "ws://127.0.0.1:\(port + 1)/v1/session")
        #expect(b.movedNote?.contains("Port \(port) is used by another program") == true)
        #expect(b.movedNote?.contains("listens on \(port + 1)") == true)
        // Our brain answers the check; the other program never did.
        #expect(BrainProcess.probe(host: "127.0.0.1", port: port + 1))
        #expect(!BrainProcess.probe(host: "127.0.0.1", port: port))
        // Asked again for the same URL: the same brain, not a third port.
        let pid = b.process?.processIdentifier
        #expect(ensure(b, url: url, spec: "fake:demo", keys: { [:] }) == .started)
        #expect(b.process?.processIdentifier == pid && b.listeningPort == port + 1)
        b.stop()
        #expect(b.listeningPort == nil && b.movedNote == nil)
    }

    /// The user picks another port in the desktop service settings while our brain runs
    /// on the port it moved to: that brain is not the one for the new URL
    /// (no owner token there), so it stops and ours starts on the new port.
    @Test(.enabled(if: BrainProcessTests.hasVenv)) func aNewBrainPortWhileOurMovedBrainRunsStartsItThere() throws {
        let b = repoBrain("moved-then-port")
        let port = freePortPair()
        let fd = foreignListener(port: port)
        defer { close(fd) }
        #expect(ensure(b, url: "ws://127.0.0.1:\(port)/v1/session", spec: "fake:demo", keys: { [:] }) == .started,
                "log: \(b.logTail())")
        #expect(b.listeningPort == port + 1)
        var other = freePort()
        while other == port || other == port + 1 { other = freePort() }
        let newURL = "ws://127.0.0.1:\(other)/v1/session"
        #expect(ensure(b, url: newURL, spec: "fake:demo", keys: { [:] }) == .started, "log: \(b.logTail())")
        #expect(b.listeningPort == other)
        let asked = try #require(URL(string: newURL))
        let own = try #require(b.ownerConnection(for: asked))
        #expect(own.url.absoluteString == newURL)
        #expect(b.movedNote == nil)
        b.stop()
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func aFreefallBrainSomeoneElseStartedIsRecognisedAndGetsNoKeys() {
        let theirs = repoBrain("theirs")
        let port = freePort()
        #expect(theirs.start(host: "127.0.0.1", port: port, providerSpec: "fake:demo", arguments: ["--self-test"], keys: [:]) == .started)
        defer { theirs.stop() }
        #expect(BrainProcess.probe(host: "127.0.0.1", port: port))
        let b = repoBrain("ours")
        var asked = false
        #expect(ensure(b, port: port, spec: "fake:demo", keys: { asked = true; return [:] }) == .alreadyRunning)
        #expect(!asked && !b.running)
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func startsTheRepoBrainAndStopsIt() {
        let b = repoBrain("live")
        let port = freePort()
        let out = b.start(host: "127.0.0.1", port: port, providerSpec: "fake:demo", arguments: ["--self-test"], keys: ["OPENAI_API_KEY": ""])
        #expect(out == .started, "log: \(b.logTail())")
        #expect(b.running && b.spec == "fake:demo")
        #expect(BrainProcess.listening(host: "127.0.0.1", port: port))
        #expect(b.logTail().contains("provider=fake:demo"))
        b.stop()
        #expect(!b.running)
        Thread.sleep(forTimeInterval: 0.3)
        #expect(!BrainProcess.listening(host: "127.0.0.1", port: port))
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func onlySourceBuildsAllowOwnKeysAndNeitherLogsThem() throws {
        let refused = repoBrain("key-refused", edition: .official)
        defer { refused.stop() }
        refused.baseEnvironment["STARDIVE_EDITION"] = "opensource"
        let refusedPort = freePort()
        let reader: (String) -> String? = { $0 == "OPENROUTER_API_KEY" ? Self.syntheticKey : nil }
        let accounts = BrainLaunch.brainKeyAccounts(provider: "OpenRouter", liveProvider: LiveProviders.appDefault)
        let denied = ensure(refused, port: refusedPort, spec: "openrouter:google/gemini-3.1-flash-lite",
                            keys: { KeychainStore.keys(for: accounts, read: reader) })
        if case .failed = denied {
            // expected: CLI enforces Raixis-only for non-self-test launches
        } else {
            Issue.record("expected non-Raixis brain launch to be refused, got \(denied)")
        }
        let refusedLog = refused.logTail()
        #expect(refusedLog.contains("Raixis") || refusedLog.contains("锐识"), "log: \(refusedLog)")
        #expect(!refusedLog.contains(Self.syntheticKey))

        let b = repoBrain("key")
        defer { b.stop() }
        b.baseEnvironment["STARDIVE_EDITION"] = "official"
        let port = freePort()
        let out = ensure(b, port: port, spec: "openrouter:google/gemini-3.1-flash-lite",
                         keys: { KeychainStore.keys(for: accounts, read: reader) })
        #expect(out == .started, "log: \(b.logTail())")
        let pid = try #require(b.process?.processIdentifier)
        let log = b.logTail()
        #expect(log.contains("uses OPENROUTER_API_KEY, from StarDive.app (Keychain)"))
        #expect(!log.contains(Self.syntheticKey))
        let argv = arguments(of: pid)
        #expect(argv.contains("serve") && !argv.joined(separator: " ").contains(Self.syntheticKey), "argv: \(argv)")
        let attrs = try FileManager.default.attributesOfItem(atPath: b.logURL.path)
        #expect((attrs[.posixPermissions] as? Int) == 0o600)
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func sourceBuildStartsWithLocalPlannerAndNoCredentials() {
        let b = repoBrain("local")
        defer { b.stop() }
        let spec = BrainLaunch.spec(provider: "Local", model: "")
        let out = ensure(b, port: freePort(), spec: spec, keys: { [:] })
        #expect(out == .started, "log: \(b.logTail())")
        #expect(b.spec == spec && !b.args.contains("--self-test"))
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func ownerTokenGoesOnlyToTheBrainWeStarted() throws {
        let b = repoBrain("owner")
        let port = freePort()
        #expect(b.start(host: "127.0.0.1", port: port, providerSpec: "fake:demo", arguments: ["--self-test"], keys: [:]) == .started,
                "log: \(b.logTail())")
        let ours = try #require(URL(string: "ws://127.0.0.1:\(port)/v1/session"))
        let token = try #require(b.ownerToken(for: ours))
        #expect(token.count == 64)
        #expect(b.ownerToken(for: try #require(URL(string: "ws://localhost:\(port)/v1/session"))) == token)
        // The session goes to the literal address the brain bound, never a
        // name that could resolve to another listener (such as one on [::1]).
        let named = try #require(URL(string: "ws://localhost:\(port)/v1/session"))
        let own = try #require(b.ownerConnection(for: named))
        #expect(own.url.absoluteString == "ws://127.0.0.1:\(port)/v1/session" && own.token == token)
        let remote = try #require(URL(string: "ws://brain.example.com:\(port)/v1/session"))
        #expect(b.ownerConnection(for: remote) == nil)
        // Never for a remote brain or another port, never in argv or the log.
        #expect(b.ownerToken(for: try #require(URL(string: "ws://brain.example.com:\(port)/v1/session"))) == nil)
        #expect(b.ownerToken(for: try #require(URL(string: "ws://127.0.0.1:\(port + 1)/v1/session"))) == nil)
        let pid = try #require(b.process?.processIdentifier)
        #expect(!arguments(of: pid).joined(separator: " ").contains(token))
        #expect(!b.logTail().contains(token))
        b.stop()
        #expect(b.ownerToken(for: ours) == nil)  // the next brain gets a new one
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func changedKeyRestartsOurBrain() throws {
        let b = repoBrain("restart")
        let port = freePort()
        var key = "sk-or-v1-first-\(UUID().uuidString)"
        #expect(ensure(b, port: port, spec: "fake:demo", keys: { ["OPENROUTER_API_KEY": key] }) == .started)
        let first = try #require(b.process?.processIdentifier)
        #expect(ensure(b, port: port, spec: "fake:demo", keys: { ["OPENROUTER_API_KEY": key] }) == .started)
        #expect(b.process?.processIdentifier == first, "same key, same brain")
        key = "sk-or-v1-second-\(UUID().uuidString)"
        #expect(ensure(b, port: port, spec: "fake:demo", keys: { ["OPENROUTER_API_KEY": key] }) == .started)
        #expect(b.process?.processIdentifier != first, "a new key restarts the brain")
        b.stop()
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func voiceSettingsReachTheBrainAndRestartIt() throws {
        let b = repoBrain("voice")
        let port = freePort()
        let url = "ws://127.0.0.1:\(port)/v1/session"
        func go(_ v: BrainLaunch.Voice) -> BrainProcess.Outcome {
            let lock = NSLock()
            var out: BrainProcess.Outcome?
            b.ensure(brainURL: url, providerSpec: "fake:demo", arguments: ["--self-test"] + v.serveArguments, keys: { [:] }) { o in
                lock.withLock { out = o }
            }
            let deadline = Date().addingTimeInterval(30)
            while lock.withLock({ out }) == nil, Date() < deadline {
                if Thread.isMainThread { RunLoop.main.run(until: Date().addingTimeInterval(0.05)) } else { Thread.sleep(forTimeInterval: 0.02) }
            }
            return lock.withLock { out } ?? .failed("timeout")
        }
        #expect(go(BrainLaunch.Voice(local: true, language: "es")) == .started, "log: \(b.logTail())")
        let first = try #require(b.process?.processIdentifier)
        let argv = arguments(of: first)
        #expect(Array(argv.suffix(4)) == ["--stt", "whisper-local", "--stt-language", "es"], "argv: \(argv)")
        let log = b.logTail()
        #expect(log.contains("audio stays on this Mac") && log.contains("Spanish"), "log: \(log)")
        #expect(go(BrainLaunch.Voice(local: true, language: "es")) == .started)
        #expect(b.process?.processIdentifier == first, "same settings, same brain")
        #expect(go(BrainLaunch.Voice(local: false, language: "es")) == .started)
        #expect(b.process?.processIdentifier != first, "a voice change restarts the brain")
        #expect(b.args == ["--self-test", "--stt-language", "es"])
        b.stop()
    }

    @Test(.enabled(if: BrainProcessTests.hasVenv)) func brainExitsWhenTheAppGoesAway() throws {
        let b = repoBrain("orphan")
        let port = freePort()
        #expect(b.start(host: "127.0.0.1", port: port, providerSpec: "fake:demo", arguments: ["--self-test"], keys: [:]) == .started)
        let p = try #require(b.process)
        b.simulateAppExit()  // what a crash or force quit does to the pipe
        let deadline = Date().addingTimeInterval(5)
        while p.isRunning, Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
        #expect(!p.isRunning, "an orphaned brain would keep stale keys and block the port")
        b.stop()
    }

    @Test func raixisSessionSyncServerAuthenticatesPeerPIDTokenAndAccount() throws {
        final class SyncBox: @unchecked Sendable {
            private let lock = NSLock()
            private var value: String? = "aW5pdGlhbA=="
            private var transientError: OSStatus? = nil
            func get() -> String? { lock.withLock { value } }
            func set(_ v: String?) { lock.withLock { value = v } }
            func setTransientError(_ status: OSStatus?) { lock.withLock { transientError = status } }
            func loadResult() -> KeychainStore.ReadResult {
                lock.withLock {
                    if let err = transientError { return .error(err) }
                    if let v = value { return .found(v) }
                    return .notFound
                }
            }
        }
        let box = SyncBox()
        let handlers = BrainProcess.RaixisSessionSyncHandlers(
            account: "RAIXIS_SESSION",
            load: { box.loadResult() },
            save: { box.set($0); return true },
            delete: { box.set(nil); return true }
        )
        let server = try BrainProcess.RaixisSessionSyncServer(handlers: handlers)
        defer { server.stop() }

        // Private 0700 directory and 0600 socket permissions.
        let sockURL = URL(fileURLWithPath: server.socketPath)
        let dirAttrs = try FileManager.default.attributesOfItem(atPath: sockURL.deletingLastPathComponent().path)
        let sockAttrs = try FileManager.default.attributesOfItem(atPath: server.socketPath)
        #expect((dirAttrs[.posixPermissions] as? Int) == 0o700)
        #expect((sockAttrs[.posixPermissions] as? Int) == 0o600)

        func sendRPC(_ payload: [String: Any]) -> [String: Any]? {
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else { return nil }
            defer { close(fd) }
            var noSigPipe: Int32 = 1
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
            var tv = timeval(tv_sec: 2, tv_usec: 0)
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
            var addr = sockaddr_un()
            addr.sun_family = sa_family_t(AF_UNIX)
            let bytes = Array(server.socketPath.utf8CString)
            withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: bytes.count) { dst in
                    for i in 0..<bytes.count { dst[i] = bytes[i] }
                }
            }
            let rc = withUnsafePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            guard rc == 0 else { return nil }
            guard var data = try? JSONSerialization.data(withJSONObject: payload) else { return nil }
            data.append(0x0A)
            _ = data.withUnsafeBytes { Darwin.write(fd, $0.baseAddress!, $0.count) }
            var resp = Data()
            var buf = [UInt8](repeating: 0, count: 4096)
            while true {
                let n = Darwin.read(fd, &buf, buf.count)
                if n <= 0 { break }
                resp.append(buf, count: n)
                if resp.contains(0x0A) { break }
            }
            return (try? JSONSerialization.jsonObject(with: resp)) as? [String: Any]
        }

        // 1. Before authorizedPID matches our PID -> rejected fail-closed.
        server.authorizedPID = getpid() + 99999
        let wrongPID = sendRPC(["op": "load", "token": server.token, "account": "RAIXIS_SESSION"])
        #expect(wrongPID == nil || (wrongPID?["ok"] as? Bool) == false)

        // 2. Authorize current PID; wrong token -> rejected.
        server.authorizedPID = getpid()
        let badToken = sendRPC(["op": "load", "token": "wrong", "account": "RAIXIS_SESSION"])
        #expect((badToken?["ok"] as? Bool) == false)

        // 3. Disallowed or missing account -> rejected.
        let badAccount = sendRPC(["op": "load", "token": server.token, "account": "OPENAI_API_KEY"])
        #expect((badAccount?["ok"] as? Bool) == false)
        let missingAccount = sendRPC(["op": "load", "token": server.token])
        #expect((missingAccount?["ok"] as? Bool) == false)

        // 3b. Malformed session save -> rejected without mutating stored value.
        let badSession = sendRPC(["op": "save", "token": server.token, "account": "RAIXIS_SESSION", "raixis_session": "not-base64!!!"])
        #expect((badSession?["ok"] as? Bool) == false)
        #expect(box.get() == "aW5pdGlhbA==")

        // 3c. Oversized payload (> 68 KiB) -> rejected.
        let huge = sendRPC([
            "op": "save",
            "token": server.token,
            "account": "RAIXIS_SESSION",
            "raixis_session": String(repeating: "A", count: 72 * 1024),
        ])
        #expect(huge == nil || (huge?["ok"] as? Bool) == false)
        #expect(box.get() == "aW5pdGlhbA==")

        // 4. Authorized load -> returns current session.
        let loaded = sendRPC(["op": "load", "token": server.token, "account": "RAIXIS_SESSION"])
        #expect((loaded?["ok"] as? Bool) == true)
        #expect(loaded?["raixis_session"] as? String == "aW5pdGlhbA==")

        // 4b. Transient Keychain error -> returns ok:false (distinct from notFound!).
        box.setTransientError(errSecInteractionNotAllowed)
        let locked = sendRPC(["op": "load", "token": server.token, "account": "RAIXIS_SESSION"])
        #expect((locked?["ok"] as? Bool) == false)
        #expect(locked?["error"] as? String == "keychain_unavailable")
        box.setTransientError(nil)

        // 5. Authorized save -> persists rotated session.
        let rotated = Data(#"{"access_token":"a2","refresh_token":"r2","expires_at":9999999999}"#.utf8).base64EncodedString()
        let saved = sendRPC(["op": "save", "token": server.token, "account": "RAIXIS_SESSION", "raixis_session": rotated])
        #expect((saved?["ok"] as? Bool) == true)
        #expect(box.get() == rotated)

        // 6. Authorized clear -> removes session; second clear stays idempotently ok:true; load returns null.
        let cleared = sendRPC(["op": "clear", "token": server.token, "account": "RAIXIS_SESSION"])
        #expect((cleared?["ok"] as? Bool) == true)
        #expect(box.get() == nil)
        let clearedAgain = sendRPC(["op": "clear", "token": server.token, "account": "RAIXIS_SESSION"])
        #expect((clearedAgain?["ok"] as? Bool) == true)
        let notFoundLoad = sendRPC(["op": "load", "token": server.token, "account": "RAIXIS_SESSION"])
        #expect((notFoundLoad?["ok"] as? Bool) == true)
        #expect(notFoundLoad?["raixis_session"] is NSNull)

        // 7. Stop removes socket and private temp dir cleanly.
        let dirPath = sockURL.deletingLastPathComponent().path
        server.stop()
        #expect(!FileManager.default.fileExists(atPath: server.socketPath))
        #expect(!FileManager.default.fileExists(atPath: dirPath))
    }

    @Test func raixisSessionSyncServerSerializesConcurrentLoadAndSave() throws {
        // Simulates a non-atomic two-step save (clear then set) to verify RaixisSessionSyncServer's
        // internal handlerLock prevents any concurrent load from ever observing a nil gap.
        final class GapStore: @unchecked Sendable {
            var value: String? = "c3RhcnQ="
        }
        let store = GapStore()
        let handlers = BrainProcess.RaixisSessionSyncHandlers(
            account: "RAIXIS_SESSION",
            load: {
                if let v = store.value { return .found(v) }
                return .notFound
            },
            save: { next in
                store.value = nil
                Thread.sleep(forTimeInterval: 0.002)
                store.value = next
                return true
            },
            delete: { store.value = nil; return true }
        )
        let server = try BrainProcess.RaixisSessionSyncServer(handlers: handlers)
        defer { server.stop() }
        server.authorizedPID = getpid()

        func connectAndSend(_ payload: [String: Any]) -> [String: Any]? {
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else { return nil }
            defer { close(fd) }
            var noSigPipe: Int32 = 1
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
            var tv = timeval(tv_sec: 2, tv_usec: 0)
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
            var addr = sockaddr_un()
            addr.sun_family = sa_family_t(AF_UNIX)
            let bytes = Array(server.socketPath.utf8CString)
            withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: bytes.count) { dst in
                    for i in 0..<bytes.count { dst[i] = bytes[i] }
                }
            }
            let rc = withUnsafePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            guard rc == 0, var data = try? JSONSerialization.data(withJSONObject: payload) else { return nil }
            data.append(0x0A)
            _ = data.withUnsafeBytes { Darwin.write(fd, $0.baseAddress!, $0.count) }
            var resp = Data()
            var buf = [UInt8](repeating: 0, count: 4096)
            while true {
                let n = Darwin.read(fd, &buf, buf.count)
                if n <= 0 { break }
                resp.append(buf, count: n)
                if resp.contains(0x0A) { break }
            }
            return (try? JSONSerialization.jsonObject(with: resp)) as? [String: Any]
        }

        let rotated = Data(#"{"access_token":"a3","refresh_token":"r3","expires_at":9999999999}"#.utf8).base64EncodedString()
        let group = DispatchGroup()
        let sawNilLock = NSLock()
        var sawNil = false
        for i in 0..<8 {
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                defer { group.leave() }
                if i % 2 == 0 {
                    _ = connectAndSend(["op": "save", "token": server.token, "account": "RAIXIS_SESSION", "raixis_session": rotated])
                } else {
                    let r = connectAndSend(["op": "load", "token": server.token, "account": "RAIXIS_SESSION"])
                    if r?["raixis_session"] is NSNull {
                        sawNilLock.withLock { sawNil = true }
                    }
                }
            }
        }
        group.wait()
        #expect(!sawNil, "concurrent load must never observe a mid-save gap")
    }

    @Test func raixisSessionSyncServerEnforcesSlowlorisDeadlineAndWorkerCap() throws {
        let handlers = BrainProcess.RaixisSessionSyncHandlers(
            account: "RAIXIS_SESSION",
            load: { .found("aW5pdA==") },
            save: { _ in true },
            delete: { true }
        )
        let server = try BrainProcess.RaixisSessionSyncServer(handlers: handlers, requestDeadlineSeconds: 0.25)
        defer { server.stop() }
        server.authorizedPID = getpid()

        func openConn() -> Int32 {
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else { return -1 }
            var noSigPipe: Int32 = 1
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
            var addr = sockaddr_un()
            addr.sun_family = sa_family_t(AF_UNIX)
            let bytes = Array(server.socketPath.utf8CString)
            withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: bytes.count) { dst in
                    for i in 0..<bytes.count { dst[i] = bytes[i] }
                }
            }
            let rc = withUnsafePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            if rc != 0 { close(fd); return -1 }
            return fd
        }

        // Slowloris trickle without newline must hit the overall deadline quickly.
        let slowFD = openConn()
        #expect(slowFD >= 0)
        defer { if slowFD >= 0 { close(slowFD) } }
        var tv = timeval(tv_sec: 2, tv_usec: 0)
        setsockopt(slowFD, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        let start = Date()
        let byte: [UInt8] = [0x7B]
        _ = Darwin.write(slowFD, byte, 1)
        Thread.sleep(forTimeInterval: 0.12)
        _ = Darwin.write(slowFD, byte, 1)
        var respBuf = [UInt8](repeating: 0, count: 512)
        var total = Data()
        while true {
            let n = Darwin.read(slowFD, &respBuf, respBuf.count)
            if n <= 0 { break }
            total.append(respBuf, count: n)
        }
        let elapsed = Date().timeIntervalSince(start)
        #expect(elapsed < 1.5, "slowloris connection must terminate at overall deadline (took \(elapsed)s)")
        if !total.isEmpty, let obj = (try? JSONSerialization.jsonObject(with: total)) as? [String: Any] {
            #expect((obj["ok"] as? Bool) == false)
        }

        // Saturate maxConcurrentWorkers (8) -> 9th connection is dropped immediately without stalling.
        var held: [Int32] = []
        defer { for fd in held { close(fd) } }
        for _ in 0..<BrainProcess.RaixisSessionSyncServer.maxConcurrentWorkers {
            let fd = openConn()
            #expect(fd >= 0)
            held.append(fd)
        }
        // Let acceptQueue dispatch all 8 sockets onto workers.
        Thread.sleep(forTimeInterval: 0.05)
        let extra = openConn()
        if extra >= 0 {
            defer { close(extra) }
            var etv = timeval(tv_sec: 1, tv_usec: 0)
            setsockopt(extra, SOL_SOCKET, SO_RCVTIMEO, &etv, socklen_t(MemoryLayout<timeval>.size))
            var b = [UInt8](repeating: 0, count: 64)
            let n = Darwin.read(extra, &b, b.count)
            #expect(n == 0, "saturated sync server must close excess connections immediately")
        }
    }

    @Test func startupRedactionSecretsScrubsRaixisSessionDecodedTokensAndMemoryKey() {
        let access = "rx-plain-access-no-prefix-12345678"
        let refresh = "rx-plain-refresh-no-prefix-87654321"
        let sessionB64 = Data(#"{"access_token":"\#(access)","refresh_token":"\#(refresh)","expires_at":9999999999}"#.utf8)
            .base64EncodedString()
        let memKey = Data(repeating: 0x5A, count: 32).base64EncodedString()
        let ownerTok = String(repeating: "a", count: 64)
        let syncTok = String(repeating: "b", count: 64)
        let apiKey = "550e8400-e29b-41d4-a716-446655440000"

        let secrets = BrainProcess.startupRedactionSecrets(
            keys: ["ARK_API_KEY": apiKey],
            ownerToken: ownerTok,
            syncToken: syncTok,
            raixisSession: sessionB64,
            memoryKey: memKey
        )
        let raw = "err \(apiKey) \(ownerTok) \(syncTok) \(sessionB64) \(access) \(refresh) \(memKey)"
        let redacted = BrainLaunch.redact(raw, secrets: secrets)
        for s in [apiKey, ownerTok, syncTok, sessionB64, access, refresh, memKey] {
            #expect(!redacted.contains(s), "failed to redact \(s)")
        }
    }
}

/// Real Keychain round trip on a throwaway service. Opt in with
/// FREEFALL_KEYCHAIN_TESTS=1 (it writes to the login Keychain, then deletes).
@Suite(.serialized) struct KeychainStoreTests {
    static var enabled: Bool { ProcessInfo.processInfo.environment["FREEFALL_KEYCHAIN_TESTS"] == "1" }

    @Test(.enabled(if: KeychainStoreTests.enabled)) func roundTripOnATestService() {
        let saved = KeychainStore.service
        KeychainStore.service = "com.starixs.StarDive.test.\(UUID().uuidString)"
        defer { KeychainStore.service = saved }
        let account = "OPENROUTER_API_KEY"
        #expect(!KeychainStore.has(account: account))
        #expect(KeychainStore.save("sk-or-v1-synthetic-roundtrip", account: account))
        #expect(KeychainStore.has(account: account))
        #expect(KeychainStore.keys(for: [account, "OPENAI_API_KEY"]) == [account: "sk-or-v1-synthetic-roundtrip"])
        #expect(KeychainStore.delete(account: account))
        #expect(!KeychainStore.has(account: account))
    }

    @Test func keysSkipsMissingAndEmpty() {
        let read: (String) -> String? = { ["A": "x", "B": ""][$0] }
        #expect(KeychainStore.keys(for: ["A", "B", "C"], read: read) == ["A": "x"])
    }
}
