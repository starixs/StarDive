import Darwin
import Foundation
import FreefallCore

/// Starts the local brain when nothing listens on the brain port, and stops it
/// when the app quits. Keys come in as environment variables for the child
/// only (never arguments, files, logs or the WebSocket), and are read from the
/// Keychain only when this class starts or checks its own brain: a brain
/// someone else runs never gets them. Output goes to
/// ~/Library/Logs/StarDive/brain.log; the three logs before it stay as
/// brain.1.log to brain.3.log (`BrainLogs`). The child exits when the app goes away
/// (its stdin closes), so a crash never leaves a brain with stale keys behind.
public final class BrainProcess {
    public enum Outcome: Equatable {
        case alreadyRunning  // someone else's brain answered; we use it as is
        case started
        case failed(String)  // plain words for the UI
    }

    private var _process: Process?
    public var process: Process? {
        get { tokenLock.withLock { _process } }
        set { tokenLock.withLock { _process = newValue } }
    }
    public private(set) var spec: String?
    public private(set) var args: [String] = []
    private var extraEnv: [String: String] = [:]
    /// The command of the brain this object started last (nil before the first start).
    public private(set) var lastCommand: BrainLaunch.Command?
    private(set) var keysPrint: Int?
    private var stdinPipe: Pipe?
    private var raixisSyncServer: RaixisSessionSyncServer?
    /// The owner token of the brain this object started, and where it
    /// listens (public #958). Behind a lock: start() runs on `queue` and can
    /// take seconds, while sessions read the token on the main thread.
    private let tokenLock = NSLock()
    /// Atomic shutdown/cancellation flag: allows `stop()` on the main thread to
    /// interrupt an in-flight `start()` polling wait immediately instead of blocking 25s+.
    private let cancelLock = NSLock()
    private var _cancelling = false
    private var probeWakers: [UUID: () -> Void] = [:]
    var cancelling: Bool {
        get { cancelLock.withLock { _cancelling } }
        set { cancelLock.withLock { _cancelling = newValue } }
    }
    var logger: ClientLogStore = .shared
    /// `port`: where the brain listens. `requested`: the port of the brain
    /// URL; they differ when another program held it (public #1048).
    private var owner: (token: String, host: String, port: Int, requested: Int)?
    /// Is the program on host:port a StarDive brain? Replaced in tests.
    public lazy var isFreefallBrain: (String, Int) -> Bool = { [weak self] host, port in
        guard let self, !self.cancelling else { return false }
        return BrainProcess.probe(host: host, port: port, registerCancel: { wake in
            guard let id = self.registerProbeWaker(wake) else { return nil }
            return { self.unregisterProbeWaker(id) }
        })
    }

    private func registerProbeWaker(_ wake: @escaping () -> Void) -> UUID? {
        cancelLock.withLock {
            if _cancelling { return nil }
            let id = UUID()
            probeWakers[id] = wake
            return id
        }
    }

    private func unregisterProbeWaker(_ id: UUID) {
        cancelLock.withLock {
            probeWakers.removeValue(forKey: id)
        }
    }

    private func cancelAllProbes() {
        let wakers = cancelLock.withLock { () -> [() -> Void] in
            _cancelling = true
            let list = Array(probeWakers.values)
            probeWakers.removeAll()
            return list
        }
        for wake in wakers {
            wake()
        }
    }
    /// How many ports after the brain URL's port are tried when another
    /// program holds it (8766 to 8775 for the default 8765).
    public static let fallbackPorts = 10
    public var startTimeout: TimeInterval = 25
    /// Overrides for tests; the app uses the defaults.
    public var install: BrainLaunch.Install? = BrainProcess.readInstall()
    public var bundlePath = Bundle.main.bundlePath
    public var patchRoot: String? = BrainProcess.defaultPatchRoot
    public var logURL = BrainProcess.defaultLogURL
    public var baseEnvironment = ProcessInfo.processInfo.environment
    let queue = DispatchQueue(label: "com.starixs.StarDive.brain")

    public static var defaultPatchRoot: String? {
        if let p = ProcessInfo.processInfo.environment["FREEFALL_UPDATE_PROFILE"], p.hasPrefix("/") {
            return p + "/brain-patches"
        }
        return nil
    }

    public static var defaultLogURL: URL {
        let dir = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Logs/StarDive")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("brain.log")
    }

    /// ~/Library/Application Support/StarDive/brain.json, written by `make app`.
    public static var installURL: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("StarDive/brain.json")
    }

    public static func readInstall() -> BrainLaunch.Install? {
        guard let d = try? Data(contentsOf: installURL) else { return nil }
        return try? JSONDecoder().decode(BrainLaunch.Install.self, from: d)
    }

    public static var uvCandidates: [String] {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return [home + "/.local/bin/uv", "/opt/homebrew/bin/uv", "/usr/local/bin/uv", home + "/.cargo/bin/uv"]
    }

    /// A `freefall` subcommand run with the installed brain's Python.
    public static func tool(_ arguments: [String]) throws -> BrainLaunch.Command {
        try BrainLaunch.tool(install: readInstall(), bundlePath: Bundle.main.bundlePath, uvCandidates: uvCandidates,
                             arguments: arguments, patchRoot: defaultPatchRoot,
                             exists: { FileManager.default.fileExists(atPath: $0) })
    }

    private let edition: AppEdition
    public init(edition: AppEdition = .current) { self.edition = edition }

    deinit {
        raixisSyncServer?.stop()
        raixisSyncServer = nil
    }

    public var running: Bool { tokenLock.withLock { _process?.isRunning == true } }

    /// The active owner token of the brain process currently tracked by this
    /// instance, for diagnostic redaction (never logged or displayed).
    public var currentOwnerToken: String? {
        tokenLock.withLock { owner?.token }
    }

    /// The owner token for a session to `brainURL`, only when that is the
    /// brain this object started and it still runs; never for a remote brain
    /// or one someone else started.
    public func ownerToken(for brainURL: URL) -> String? {
        guard running, let ep = BrainLaunch.localEndpoint(brainURL.absoluteString) else { return nil }
        tokenLock.lock()
        defer { tokenLock.unlock() }
        guard let o = owner, o.host == ep.host, o.port == ep.port || o.requested == ep.port else { return nil }
        return o.token
    }

    /// The session URL and owner token for the brain this object started:
    /// the URL names the literal address that brain bound (127.0.0.1, not
    /// "localhost"), so the name cannot resolve to another listener such
    /// as one on [::1] that would relay the proof. nil for any other brain.
    public func ownerConnection(for brainURL: URL) -> (url: URL, token: String)? {
        guard let token = ownerToken(for: brainURL), let ep = BrainLaunch.localEndpoint(brainURL.absoluteString),
              var c = URLComponents(url: brainURL, resolvingAgainstBaseURL: false) else { return nil }
        c.percentEncodedHost = ep.host.contains(":") ? "[\(ep.host)]" : ep.host
        c.port = listeningPort ?? ep.port
        guard let url = c.url else { return nil }
        return (url, token)
    }

    /// Where the brain this object started listens, while it runs.
    public var listeningPort: Int? {
        tokenLock.lock()
        defer { tokenLock.unlock() }
        return _process?.isRunning == true ? owner?.port : nil
    }

    /// The brain URL's port is held by another program and our brain listens
    /// on the next free one: one sentence for Settings > Brain, else nil.
    public var movedNote: String? {
        tokenLock.lock()
        defer { tokenLock.unlock() }
        guard _process?.isRunning == true, let o = owner, o.port != o.requested else { return nil }
        return "Port \(o.requested) is used by another program (not a StarDive brain), so StarDive's brain "
            + "listens on \(o.port) this time."
    }

    private func setOwner(_ value: (token: String, host: String, port: Int, requested: Int)?) {
        tokenLock.lock()
        owner = value
        tokenLock.unlock()
    }

    /// True when something accepts TCP connections on host:port (IPv4 and IPv6).
    /// Uses `O_NONBLOCK` + `poll` with a 200 ms cap and optional cancellation slices
    /// so stalled sockets never freeze exit.
    public static func listening(
        host: String,
        port: Int,
        timeoutMs: Int32 = 200,
        isCancelled: (() -> Bool)? = nil
    ) -> Bool {
        guard (1...65535).contains(port) else { return false }
        if isCancelled?() == true { return false }
        let cleanHost = host.trimmingCharacters(in: CharacterSet(charactersIn: "[] "))
        guard !cleanHost.isEmpty else { return false }
        var hints = addrinfo()
        hints.ai_family = AF_UNSPEC
        hints.ai_socktype = SOCK_STREAM
        hints.ai_protocol = IPPROTO_TCP
        var res: UnsafeMutablePointer<addrinfo>?
        guard getaddrinfo(cleanHost, String(port), &hints, &res) == 0, let head = res else { return false }
        defer { freeaddrinfo(head) }
        var cur: UnsafeMutablePointer<addrinfo>? = head
        let capMs = max(1, timeoutMs)
        while let info = cur {
            if isCancelled?() == true { return false }
            let fd = socket(info.pointee.ai_family, info.pointee.ai_socktype, info.pointee.ai_protocol)
            if fd >= 0 {
                defer { close(fd) }
                _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
                let flags = fcntl(fd, F_GETFL, 0)
                if flags >= 0 { _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK) }
                let r = connect(fd, info.pointee.ai_addr, info.pointee.ai_addrlen)
                if r == 0 { return true }
                if errno == EINPROGRESS {
                    let deadline = DispatchTime.now().uptimeNanoseconds &+ UInt64(capMs) * 1_000_000
                    while true {
                        if isCancelled?() == true { return false }
                        let now = DispatchTime.now().uptimeNanoseconds
                        if now >= deadline { break }
                        let remMs = Int32(min(UInt64(Int32.max), (deadline - now + 999_999) / 1_000_000))
                        let sliceMs = isCancelled == nil ? max(1, remMs) : max(1, min(remMs, 25))
                        var pfd = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
                        let pr = poll(&pfd, 1, sliceMs)
                        if pr == 0 { continue }
                        if pr < 0 && errno == EINTR { continue }
                        if pr > 0 && (pfd.revents & Int16(POLLOUT)) != 0 {
                            var soError: Int32 = 0
                            var len = socklen_t(MemoryLayout<Int32>.size)
                            if getsockopt(fd, SOL_SOCKET, SO_ERROR, &soError, &len) == 0 && soError == 0 {
                                return true
                            }
                        }
                        break
                    }
                }
            }
            cur = info.pointee.ai_next
        }
        return false
    }

    /// Make sure a brain answers at `brainURL`. Starts one with `providerSpec`
    /// when the URL is local and nothing listens; restarts our own child when
    /// the spec or a key changed. `keys` (the Keychain read) is called only for
    /// a brain this object starts or already owns. Calls `done` on the main queue.
    /// `arguments`: extra `serve` flags (voice settings); a change restarts our child too.
    public func ensure(brainURL: String, providerSpec: String, arguments: [String] = [],
                       environment: [String: String] = [:],
                       keys: @escaping () -> [String: String], done: @escaping (Outcome) -> Void) {
        guard let ep = BrainLaunch.localEndpoint(brainURL) else {
            DispatchQueue.main.async { done(.alreadyRunning) }  // remote brain: not ours to start
            return
        }
        queue.async { [self] in
            if cancelling {
                logger.log(.brain, "brain ensure aborted due to shutdown")
                DispatchQueue.main.async { done(.failed("Brain start cancelled")) }
                return
            }
            var current: [String: String]?
            if running {
                let k = keys()
                current = k
                var reasons: [String] = []
                if spec != providerSpec { reasons.append("spec") }
                if args != arguments { reasons.append("args") }
                if extraEnv != environment { reasons.append("env") }
                if keysPrint != BrainLaunch.fingerprint(k) { reasons.append("keys") }
                if !reasons.isEmpty {
                    logger.log(.brain, "restarting local brain reason=\(reasons.joined(separator: ","))")
                    stopNow(reason: "restart_\(reasons.joined(separator: "_"))")
                }
            }
            // The brain URL changed (another port) while our brain runs, maybe
            // on the port it moved to: it is not the brain for this URL, and a
            // session there would get no owner token. Stop it; one starts below.
            if running, let u = URL(string: brainURL), ownerToken(for: u) == nil {
                logger.log(.brain, "restarting local brain reason=url_port_changed target_port=\(ep.port)")
                stopNow(reason: "url_port_changed")
            }
            // Our brain for this URL, on its port or the one it moved to.
            if running, let port = listeningPort,
               Self.listening(host: ep.host, port: port, isCancelled: { self.cancelling })
            {
                DispatchQueue.main.async { done(.started) }
                return
            }
            if cancelling {
                logger.log(.brain, "brain ensure aborted before probe due to shutdown")
                DispatchQueue.main.async { done(.failed("Brain start cancelled")) }
                return
            }
            var port = ep.port
            if Self.listening(host: ep.host, port: ep.port, isCancelled: { self.cancelling }) {
                if cancelling {
                    logger.log(.brain, "brain ensure aborted before brain probe due to shutdown")
                    DispatchQueue.main.async { done(.failed("Brain start cancelled")) }
                    return
                }
                if isFreefallBrain(ep.host, ep.port) {
                    // A StarDive brain someone else runs: never given our keys.
                    logger.log(.brain, "detected external StarDive brain on port=\(ep.port); skipping managed launch")
                    DispatchQueue.main.async { done(.alreadyRunning) }
                    return
                }
                if cancelling {
                    logger.log(.brain, "brain ensure aborted during probe due to shutdown")
                    DispatchQueue.main.async { done(.failed("Brain start cancelled")) }
                    return
                }
                // Another program holds the port (Docker Desktop, public #1048):
                // never used as the brain. Ours starts on the next free port.
                let next = Self.nextFreePort(
                    after: ep.port,
                    count: Self.fallbackPorts,
                    isCancelled: { self.cancelling }
                ) {
                    !Self.listening(host: ep.host, port: $0, isCancelled: { self.cancelling })
                }
                if cancelling {
                    logger.log(.brain, "brain ensure aborted during port scan due to shutdown")
                    DispatchQueue.main.async { done(.failed("Brain start cancelled")) }
                    return
                }
                guard let next else {
                    logger.log(.brain, level: .error, "brain port migration failed: ports \(ep.port)...\(ep.port + Self.fallbackPorts) occupied")
                    let why = BrainLaunch.portsTakenMessage(port: ep.port, count: Self.fallbackPorts)
                    DispatchQueue.main.async { done(.failed(why)) }
                    return
                }
                logger.log(.brain, level: .warning, "port \(ep.port) occupied by non-StarDive process; migrating brain to port \(next)")
                port = next
            }
            if cancelling {
                logger.log(.brain, "brain ensure aborted before start due to shutdown")
                DispatchQueue.main.async { done(.failed("Brain start cancelled")) }
                return
            }
            let outcome = start(host: ep.host, port: port, requested: ep.port, providerSpec: providerSpec,
                                arguments: arguments, environment: environment, keys: current ?? keys())
            DispatchQueue.main.async { done(outcome) }
        }
    }

    /// The first port after `port` (up to `count` of them) that `isFree` accepts,
    /// stopping early if `isCancelled` becomes true.
    static func nextFreePort(
        after port: Int,
        count: Int,
        isCancelled: (() -> Bool)? = nil,
        isFree: (Int) -> Bool
    ) -> Int? {
        guard port < 65535, count > 0 else { return nil }
        for candidate in (port + 1)...min(port + count, 65535) {
            if isCancelled?() == true { return nil }
            if isFree(candidate) {
                if isCancelled?() == true { return nil }
                return candidate
            }
        }
        return nil
    }

    /// A StarDive brain upgrades a WebSocket on any path and closes one on a
    /// path other than /v1/session with 1008 "expected /v1/session"
    /// (server/__init__.py `websocket`), before any session exists. So a
    /// request to another path tells it apart from Docker Desktop, a web
    /// server or any other program, without a session, keys or a frame.
    /// Never through a proxy; `timeout` caps the whole check.
    public static func probe(host: String, port: Int, timeout: TimeInterval = 1) -> Bool {
        probe(host: host, port: port, timeout: timeout, registerCancel: nil)
    }

    /// Cancellable variant of `probe(host:port:timeout:)` whose semaphore can be
    /// woken immediately by `stop()`.
    static func probe(
        host: String,
        port: Int,
        timeout: TimeInterval = 1,
        registerCancel: ((@escaping () -> Void) -> (() -> Void)?)?
    ) -> Bool {
        let h = host.contains(":") ? "[\(host)]" : host
        guard let url = URL(string: "ws://\(h):\(port)/v1/freefall-probe") else { return false }
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = timeout
        config.connectionProxyDictionary = [:]
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel() }
        let task = session.webSocketTask(with: url)
        let lock = NSLock()
        var answer = false
        var signalled = false
        let finished = DispatchSemaphore(value: 0)
        let signalOnce: () -> Void = {
            let shouldSignal = lock.withLock { () -> Bool in
                if signalled { return false }
                signalled = true
                return true
            }
            if shouldSignal { finished.signal() }
        }
        var unregister: (() -> Void)?
        if let registerCancel {
            guard let unreg = registerCancel({
                task.cancel()
                signalOnce()
            }) else {
                return false
            }
            unregister = unreg
        }
        defer { unregister?() }
        task.receive { _ in
            let reason = task.closeReason.map { String(decoding: $0, as: UTF8.self) }
            let isBrain = task.closeCode.rawValue == 1008 && reason == "expected /v1/session"
            lock.withLock { answer = isBrain }
            signalOnce()
        }
        task.resume()
        _ = finished.wait(timeout: .now() + timeout)
        task.cancel()
        return lock.withLock { answer }
    }

    /// Optional provider supplying Keychain-owned secrets (Raixis session &
    /// memory key) to pass over the brain's stdin pipe instead of `/usr/bin/security`.
    public var readAppSecrets: (() -> (raixisSession: String?, memoryKey: String?))?

    /// Handlers backing the private AF_UNIX Keychain sync server hosted for the
    /// child brain process (allowing rotated Raixis refresh tokens to persist
    /// back into the app-owned Keychain item without calling `/usr/bin/security`).
    public struct RaixisSessionSyncHandlers: Sendable {
        public let account: String
        public let load: @Sendable () -> KeychainStore.ReadResult
        public let save: @Sendable (String) -> Bool
        public let delete: @Sendable () -> Bool

        public init(
            account: String,
            load: @escaping @Sendable () -> KeychainStore.ReadResult,
            save: @escaping @Sendable (String) -> Bool,
            delete: @escaping @Sendable () -> Bool
        ) {
            self.account = account
            self.load = load
            self.save = save
            self.delete = delete
        }
    }

    /// Optional override for tests; in the real app (`readAppSecrets != nil`),
    /// defaults automatically to app-owned Keychain operations for the active
    /// Raixis session account (`RAIXIS_SESSION` / `RAIXIS_TEST_SESSION`).
    public var raixisSessionSync: RaixisSessionSyncHandlers?

    private static func defaultKeychainSyncHandlers() -> RaixisSessionSyncHandlers {
        let account = RaixisAccount.testGateway ? "RAIXIS_TEST_SESSION" : "RAIXIS_SESSION"
        return RaixisSessionSyncHandlers(
            account: account,
            load: { KeychainStore.readWithStatus(account: account) },
            save: { KeychainStore.saveAppOwned($0, account: account) },
            delete: { KeychainStore.deleteIdempotent(account: account) }
        )
    }

    /// Collect all secrets passed to a spawned brain process (including raw and
    /// decoded Raixis session tokens and the memory key) so startup-failure logs
    /// never leak credentials.
    static func startupRedactionSecrets(
        keys: [String: String],
        ownerToken: String,
        syncToken: String?,
        raixisSession: String?,
        memoryKey: String?
    ) -> [String] {
        var out = Array(keys.values)
        out.append(ownerToken)
        if let syncToken, !syncToken.isEmpty { out.append(syncToken) }
        if let memoryKey, !memoryKey.isEmpty {
            let clean = memoryKey.trimmingCharacters(in: .whitespacesAndNewlines)
            if !clean.isEmpty { out.append(clean) }
        }
        if let raixisSession, !raixisSession.isEmpty {
            let clean = raixisSession.trimmingCharacters(in: .whitespacesAndNewlines)
            if !clean.isEmpty {
                out.append(clean)
                let decodedData = Data(base64Encoded: clean) ?? Data(clean.utf8)
                if let obj = (try? JSONSerialization.jsonObject(with: decodedData)) as? [String: Any] {
                    for field in ["access_token", "refresh_token"] {
                        if let tok = obj[field] as? String {
                            let trimmed = tok.trimmingCharacters(in: .whitespacesAndNewlines)
                            if !trimmed.isEmpty { out.append(trimmed) }
                        }
                    }
                }
            }
        }
        return out
    }

    /// Private `0700`-dir / `0600`-socket `AF_UNIX` server that lets only the
    /// spawned brain child (`LOCAL_PEERPID == childPID` AND constant-time token)
    /// load/save/clear its allowlisted Raixis session in the app-owned Keychain.
    public final class RaixisSessionSyncServer: @unchecked Sendable {
        public enum SyncError: Error {
            case invalidAccount
            case directorySetupFailed
            case socketFailed
        }

        public static let allowedAccounts: Set<String> = ["RAIXIS_SESSION", "RAIXIS_TEST_SESSION"]
        static let maxConcurrentWorkers = 8
        private static let solLocal: Int32 = 0
        private static let localPeerPID: Int32 = 0x002
        private static let maxRequestBytes = 64 * 1024 + 4096
        private static let maxSessionBytes = 64 * 1024

        public let socketPath: String
        public let token: String
        private let dirPath: String
        private let handlers: RaixisSessionSyncHandlers
        private let requestDeadlineSeconds: TimeInterval
        private let listenFD: Int32
        private let acceptQueue = DispatchQueue(label: "com.starixs.StarDive.raixis-sync.accept")
        private let workerQueue = DispatchQueue(label: "com.starixs.StarDive.raixis-sync.worker", attributes: .concurrent)
        private let stateLock = NSLock()
        private let handlerLock = NSLock()
        private var _authorizedPID: pid_t = -1
        private var _activeWorkers = 0
        private var _stopped = false
        private var source: DispatchSourceRead?

        public var authorizedPID: pid_t {
            get { stateLock.withLock { _authorizedPID } }
            set { stateLock.withLock { _authorizedPID = newValue } }
        }

        public init(handlers: RaixisSessionSyncHandlers, requestDeadlineSeconds: TimeInterval = 5.0) throws {
            guard Self.allowedAccounts.contains(handlers.account) else {
                throw SyncError.invalidAccount
            }
            self.handlers = handlers
            self.requestDeadlineSeconds = max(0.05, requestDeadlineSeconds)
            self.token = BrainLaunch.newOwnerToken()

            let suffix = String(BrainLaunch.newOwnerToken().prefix(16))
            var dirURL = FileManager.default.temporaryDirectory
                .appendingPathComponent("stardive-ksync-\(suffix)", isDirectory: true)
            if (dirURL.path + "/s.sock").utf8.count > 100 {
                // Verify /tmp is root-owned sticky before using it as short-path fallback.
                var tmpStat = stat()
                guard stat("/tmp", &tmpStat) == 0,
                      tmpStat.st_uid == 0,
                      (tmpStat.st_mode & S_ISVTX) != 0
                else {
                    throw SyncError.directorySetupFailed
                }
                dirURL = URL(fileURLWithPath: "/tmp/stardive-ksync-\(getuid())-\(suffix)", isDirectory: true)
            }
            let dirPath = dirURL.path
            let sockPath = dirPath + "/s.sock"
            guard sockPath.utf8.count <= 100 else {
                throw SyncError.directorySetupFailed
            }
            do {
                try FileManager.default.createDirectory(
                    atPath: dirPath,
                    withIntermediateDirectories: false,
                    attributes: [.posixPermissions: 0o700]
                )
            } catch {
                throw SyncError.directorySetupFailed
            }
            guard chmod(dirPath, 0o700) == 0 else {
                try? FileManager.default.removeItem(atPath: dirPath)
                throw SyncError.directorySetupFailed
            }

            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else {
                try? FileManager.default.removeItem(atPath: dirPath)
                throw SyncError.socketFailed
            }
            _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
            let flags = fcntl(fd, F_GETFL, 0)
            if flags >= 0 { _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK) }

            var addr = sockaddr_un()
            addr.sun_family = sa_family_t(AF_UNIX)
            let cPath = Array(sockPath.utf8CString)
            withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: cPath.count) { dst in
                    for i in 0..<cPath.count { dst[i] = cPath[i] }
                }
            }
            let bound = withUnsafePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            guard bound == 0, chmod(sockPath, 0o600) == 0, listen(fd, 8) == 0 else {
                close(fd)
                unlink(sockPath)
                try? FileManager.default.removeItem(atPath: dirPath)
                throw SyncError.socketFailed
            }

            self.dirPath = dirPath
            self.socketPath = sockPath
            self.listenFD = fd

            let src = DispatchSource.makeReadSource(fileDescriptor: fd, queue: acceptQueue)
            src.setEventHandler { [weak self] in
                self?.acceptPending()
            }
            src.setCancelHandler {
                close(fd)
            }
            self.source = src
            src.resume()
        }

        deinit {
            stop()
        }

        public func stop() {
            let srcToCancel: DispatchSourceRead? = stateLock.withLock {
                if _stopped { return nil }
                _stopped = true
                _authorizedPID = -1
                let s = source
                source = nil
                return s
            }
            if let srcToCancel {
                srcToCancel.cancel()
            }
            unlink(socketPath)
            try? FileManager.default.removeItem(atPath: dirPath)
        }

        private func isAuthorizedPeer(_ fd: Int32) -> Bool {
            var peerPID: pid_t = 0
            var pidLen = socklen_t(MemoryLayout<pid_t>.size)
            let gotPeer = getsockopt(fd, Self.solLocal, Self.localPeerPID, &peerPID, &pidLen) == 0
                && pidLen == socklen_t(MemoryLayout<pid_t>.size)
                && peerPID > 0
            let expectedPID = authorizedPID
            return gotPeer && expectedPID > 0 && peerPID == expectedPID
        }

        private func acceptPending() {
            while true {
                let clientFD = accept(listenFD, nil, nil)
                if clientFD < 0 {
                    if errno == EINTR { continue }
                    break
                }
                _ = fcntl(clientFD, F_SETFD, FD_CLOEXEC)
                var noSigPipe: Int32 = 1
                _ = setsockopt(clientFD, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, socklen_t(MemoryLayout<Int32>.size))
                let cflags = fcntl(clientFD, F_GETFL, 0)
                if cflags >= 0 && (cflags & O_NONBLOCK) != 0 {
                    _ = fcntl(clientFD, F_SETFL, cflags & ~O_NONBLOCK)
                }
                // Check kernel peer PID before occupying any worker slot so unauthorized peers
                // cannot starve the worker pool.
                guard isAuthorizedPeer(clientFD) else {
                    var fastTV = timeval(tv_sec: 0, tv_usec: 100_000)
                    _ = setsockopt(clientFD, SOL_SOCKET, SO_SNDTIMEO, &fastTV, socklen_t(MemoryLayout<timeval>.size))
                    Self.writeJSON(["ok": false, "error": "unauthorized"], to: clientFD)
                    close(clientFD)
                    continue
                }
                let admitted = stateLock.withLock { () -> Bool in
                    guard !_stopped, _activeWorkers < Self.maxConcurrentWorkers else { return false }
                    _activeWorkers += 1
                    return true
                }
                guard admitted else {
                    close(clientFD)
                    continue
                }
                var tv = timeval(tv_sec: 2, tv_usec: 0)
                _ = setsockopt(clientFD, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
                _ = setsockopt(clientFD, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

                workerQueue.async { [weak self] in
                    defer {
                        close(clientFD)
                        if let self {
                            self.stateLock.withLock { self._activeWorkers -= 1 }
                        }
                    }
                    self?.handleConnection(clientFD)
                }
            }
        }

        private static func writeJSON(_ obj: [String: Any], to fd: Int32) {
            guard var data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) else { return }
            data.append(0x0A)
            data.withUnsafeBytes { rawBuf in
                guard let base = rawBuf.baseAddress else { return }
                var written = 0
                while written < data.count {
                    let n = Darwin.write(fd, base.advanced(by: written), data.count - written)
                    if n > 0 {
                        written += n
                    } else if n < 0 && errno == EINTR {
                        continue
                    } else {
                        break
                    }
                }
            }
        }

        private static func isValidEncodedSession(_ encoded: String) -> Bool {
            let trimmed = encoded.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty,
                  trimmed.utf8.count <= maxSessionBytes,
                  let decoded = Data(base64Encoded: trimmed),
                  let obj = (try? JSONSerialization.jsonObject(with: decoded)) as? [String: Any],
                  let access = obj["access_token"] as? String, !access.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  let refresh = obj["refresh_token"] as? String, !refresh.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            else {
                return false
            }
            return true
        }

        private func handleConnection(_ fd: Int32) {
            guard isAuthorizedPeer(fd) else {
                Self.writeJSON(["ok": false, "error": "unauthorized"], to: fd)
                return
            }

            // Enforce a monotonic overall request read deadline so slowloris trickling cannot
            // hold a worker slot past `requestDeadlineSeconds`.
            let deadlineNanos = DispatchTime.now().uptimeNanoseconds
                &+ UInt64(requestDeadlineSeconds * 1_000_000_000)
            var buf = Data()
            var chunk = [UInt8](repeating: 0, count: 4096)
            var foundNewline = false
            while buf.count < Self.maxRequestBytes {
                let nowNanos = DispatchTime.now().uptimeNanoseconds
                if nowNanos >= deadlineNanos { break }
                let remUsec = max(UInt64(1_000), min(UInt64(2_000_000), (deadlineNanos - nowNanos) / 1_000))
                var rcvTV = timeval(tv_sec: Int(remUsec / 1_000_000), tv_usec: Int32(remUsec % 1_000_000))
                _ = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &rcvTV, socklen_t(MemoryLayout<timeval>.size))

                let n = Darwin.read(fd, &chunk, min(chunk.count, Self.maxRequestBytes - buf.count))
                if n > 0 {
                    if let nl = chunk[0..<n].firstIndex(of: 0x0A) {
                        buf.append(contentsOf: chunk[0..<nl])
                        foundNewline = true
                        break
                    }
                    buf.append(contentsOf: chunk[0..<n])
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    break
                }
            }
            guard foundNewline,
                  let req = (try? JSONSerialization.jsonObject(with: buf)) as? [String: Any],
                  let presented = req["token"] as? String,
                  BrainLaunch.proofsMatch(presented, token),
                  let op = req["op"] as? String
            else {
                Self.writeJSON(["ok": false, "error": "unauthorized"], to: fd)
                return
            }
            guard let reqAccount = req["account"] as? String,
                  Self.allowedAccounts.contains(reqAccount),
                  reqAccount == handlers.account
            else {
                Self.writeJSON(["ok": false, "error": "invalid_account"], to: fd)
                return
            }
            switch op {
            case "load":
                let result = handlerLock.withLock { handlers.load() }
                switch result {
                case .found(let current):
                    Self.writeJSON(["ok": true, "raixis_session": current], to: fd)
                case .notFound:
                    Self.writeJSON(["ok": true, "raixis_session": NSNull()], to: fd)
                case .error:
                    Self.writeJSON(["ok": false, "error": "keychain_unavailable"], to: fd)
                }
            case "save":
                guard let encoded = req["raixis_session"] as? String,
                      Self.isValidEncodedSession(encoded)
                else {
                    Self.writeJSON(["ok": false, "error": "invalid_session"], to: fd)
                    return
                }
                let clean = encoded.trimmingCharacters(in: .whitespacesAndNewlines)
                let ok = handlerLock.withLock { handlers.save(clean) }
                Self.writeJSON(["ok": ok], to: fd)
            case "clear":
                let ok = handlerLock.withLock { handlers.delete() }
                Self.writeJSON(["ok": ok], to: fd)
            default:
                Self.writeJSON(["ok": false, "error": "unsupported_op"], to: fd)
            }
        }
    }

    func start(host: String, port: Int, requested: Int? = nil, providerSpec: String, arguments: [String] = [],
               environment: [String: String] = [:], keys: [String: String]) -> Outcome {
        if cancelling {
            logger.log(.brain, "brain start skipped: cancellation requested")
            return .failed("Brain start cancelled")
        }
        let cmd: BrainLaunch.Command
        do {
            cmd = try BrainLaunch.command(
                install: install ?? Self.readInstall(), bundlePath: bundlePath, uvCandidates: Self.uvCandidates,
                host: host, port: port, providerSpec: providerSpec, extraArguments: arguments,
                patchRoot: patchRoot, exists: { FileManager.default.fileExists(atPath: $0) })
        } catch {
            logger.log(.brain, level: .error, "brain launch failed: interpreter not installed")
            return .failed(BrainLaunch.notInstalledMessage)
        }
        lastCommand = cmd
        let p = Process()
        p.executableURL = URL(fileURLWithPath: cmd.executable)
        p.arguments = cmd.arguments
        let token = BrainLaunch.newOwnerToken()
        p.environment = BrainLaunch.childEnvironment(base: baseEnvironment, keys: keys, ownerToken: token,
                                                     providerSpec: providerSpec, extraEnv: environment,
                                                     edition: edition, secretsViaStdin: true)
        let appSecrets = readAppSecrets?()
        raixisSyncServer?.stop()
        raixisSyncServer = nil
        let effectiveSyncHandlers = raixisSessionSync ?? (readAppSecrets != nil ? Self.defaultKeychainSyncHandlers() : nil)
        let syncServer: RaixisSessionSyncServer?
        if let effectiveSyncHandlers {
            syncServer = try? RaixisSessionSyncServer(handlers: effectiveSyncHandlers)
        } else {
            syncServer = nil
        }
        let secretsLine = BrainLaunch.secretsPayload(
            ownerToken: token,
            keys: keys,
            providerSpec: providerSpec,
            edition: edition,
            raixisSession: appSecrets?.raixisSession,
            memoryKey: appSecrets?.memoryKey,
            raixisSyncSocket: syncServer?.socketPath,
            raixisSyncToken: syncServer?.token
        )
        let log = logURL
        // Owner-only log (0600): it never holds keys, but it holds what the brain said.
        // The last run's log moves to brain.1.log first, so a restart after the
        // brain stopped keeps the error that stopped it.
        BrainLogs.rotate(log)
        if let h = try? FileHandle(forWritingTo: log) {
            p.standardOutput = h
            p.standardError = h
        }
        let pipe = Pipe()  // we keep the write end; it closes when this app exits
        p.standardInput = pipe
        logger.log(.brain, "starting local brain host=\(host) port=\(port) requested=\(requested ?? port) spec=\(providerSpec) bundled=\(cmd.bundled)")
        do {
            try p.run()
        } catch {
            syncServer?.stop()
            logger.log(.brain, level: .error, "brain process spawn failed: \(error.localizedDescription)")
            return .failed("Could not start the brain (\(cmd.executable)): \(error.localizedDescription)")
        }
        syncServer?.authorizedPID = p.processIdentifier
        raixisSyncServer = syncServer
        try? pipe.fileHandleForWriting.write(contentsOf: secretsLine)
        process = p
        setOwner((token, host, port, requested ?? port))
        spec = providerSpec
        args = arguments
        extraEnv = environment
        keysPrint = BrainLaunch.fingerprint(keys)
        stdinPipe = pipe
        let deadline = Date().addingTimeInterval(startTimeout)
        while Date() < deadline {
            if cancelling {
                logger.log(.brain, "brain startup polling interrupted by stop() pid=\(p.processIdentifier) port=\(port)")
                stopNow(reason: "cancelled_during_start")
                return .failed("Brain start cancelled")
            }
            if Self.listening(host: host, port: port, isCancelled: { self.cancelling }) {
                logger.log(.brain, "local brain ready pid=\(p.processIdentifier) port=\(port)")
                return .started
            }
            if !p.isRunning {
                let term = p.terminationReason == .uncaughtSignal ? "signal" : "exit"
                logger.log(.brain, level: .error, "local brain exited before ready pid=\(p.processIdentifier) termination=\(term) status=\(p.terminationStatus)")
                break
            }
            // Slice the 200 ms poll interval into 25 ms steps so stop() cancels promptly.
            for _ in 0..<8 {
                if cancelling || !p.isRunning { break }
                Thread.sleep(forTimeInterval: 0.025)
            }
        }
        if p.isRunning {
            logger.log(.brain, level: .error, "local brain startup timed out after \(Int(startTimeout))s pid=\(p.processIdentifier) port=\(port)")
        }
        let redactSecrets = Self.startupRedactionSecrets(
            keys: keys,
            ownerToken: token,
            syncToken: syncServer?.token,
            raixisSession: appSecrets?.raixisSession,
            memoryKey: appSecrets?.memoryKey
        )
        let tail = BrainLaunch.redact(logTail(), secrets: redactSecrets)
        stopNow(reason: "start_failed")
        return .failed(BrainLaunch.explain(logTail: tail, port: port, bundled: cmd.bundled))
    }

    /// The app went away without quitting cleanly (tests only): close the
    /// brain's stdin as a crash would, and forget the child.
    func simulateAppExit() {
        raixisSyncServer?.stop()
        raixisSyncServer = nil
        try? stdinPipe?.fileHandleForWriting.close()
        stdinPipe = nil
    }

    func logTail(bytes: Int = 4000) -> String {
        ClientLogs.readTail(from: logURL, maxBytes: bytes) ?? ""
    }

    func stopNow(reason: String = "stop") {
        guard let p = process else { return }
        let pid = p.processIdentifier
        if p.isRunning {
            p.terminate()
            let deadline = Date().addingTimeInterval(3)
            while p.isRunning, Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
            if p.isRunning {
                if pid > 0 {
                    logger.log(.brain, level: .warning, "brain pid=\(pid) ignored SIGTERM (\(reason)); sending SIGKILL")
                    kill(pid, SIGKILL)
                    // Bounded wait after SIGKILL so the kernel reclaims the listening socket
                    // before a subsequent launch probes the port.
                    let killDeadline = Date().addingTimeInterval(1)
                    while p.isRunning, Date() < killDeadline { Thread.sleep(forTimeInterval: 0.02) }
                    if p.isRunning {
                        logger.log(.brain, level: .error, "brain pid=\(pid) still alive 1s after SIGKILL")
                    }
                } else {
                    logger.log(.brain, level: .warning, "brain ignored SIGTERM (\(reason)) with non-positive pid=\(pid); skipping SIGKILL")
                }
            }
        }
        if !p.isRunning {
            let term = p.terminationReason == .uncaughtSignal ? "signal" : "exit"
            logger.log(.brain, "brain stopped pid=\(pid) reason=\(reason) termination=\(term) status=\(p.terminationStatus)")
        }
        raixisSyncServer?.stop()
        raixisSyncServer = nil
        try? stdinPipe?.fileHandleForWriting.close()
        stdinPipe = nil
        process = nil
        setOwner(nil)
        spec = nil
        args = []
        extraEnv = [:]
        keysPrint = nil
    }

    /// Stop the brain we started (no-op for a brain someone else runs).
    /// Sets `cancelling = true` and wakes any in-flight `probe()` semaphore before
    /// syncing on `queue` so shutdown never stalls on slow probes or port scans.
    public func stop() {
        cancelAllProbes()
        queue.sync {
            stopNow(reason: "app_stop")
            cancelLock.withLock {
                _cancelling = false
                probeWakers.removeAll()
            }
        }
    }
}
