import Foundation
import FreefallCore

/// Weak proxy so `URLSession` does not retain `BrainConnection` in a strong cycle
/// when callers drop a connection without calling `close()`.
private final class WeakDelegateProxy: NSObject, URLSessionWebSocketDelegate {
    weak var owner: BrainConnection?
    init(owner: BrainConnection) { self.owner = owner }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didOpenWithProtocol protocol: String?
    ) {
        owner?.urlSession(session, webSocketTask: webSocketTask, didOpenWithProtocol: `protocol`)
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        owner?.urlSession(session, webSocketTask: webSocketTask, didCloseWith: closeCode, reason: reason)
    }
}

/// One WebSocket to the brain (`/v1/session`). Text frames are JSON
/// envelopes, binary frames are media. Callbacks arrive on the main queue.
public final class BrainConnection: NSObject, URLSessionWebSocketDelegate {
    public let url: URL
    private let lock = NSLock()
    private var _onEvent: ((Envelope) -> Void)?
    private var _onMedia: ((MediaFrame) -> Void)?
    private var _onOpen: (() -> Void)?
    private var _onClose: ((String) -> Void)?
    public var onEvent: ((Envelope) -> Void)? {
        get { lock.withLock { _onEvent } }
        set { lock.withLock { _onEvent = newValue } }
    }
    public var onMedia: ((MediaFrame) -> Void)? {
        get { lock.withLock { _onMedia } }
        set { lock.withLock { _onMedia = newValue } }
    }
    public var onOpen: (() -> Void)? {
        get { lock.withLock { _onOpen } }
        set { lock.withLock { _onOpen = newValue } }
    }
    public var onClose: ((String) -> Void)? {
        get { lock.withLock { _onClose } }
        set { lock.withLock { _onClose = newValue } }
    }
    var task: URLSessionWebSocketTask?
    var session: URLSession?
    private var _isOpen = false
    public var isOpen: Bool { lock.withLock { _isOpen } }
    private var _sentFrames = 0
    public var sentFrames: Int { lock.withLock { _sentFrames } }
    private var _sentEvents = 0
    public var sentEvents: Int { lock.withLock { _sentEvents } }
    private var _droppedFrames = 0
    public var droppedFrames: Int { lock.withLock { _droppedFrames } }
    private var _inFlightVideo = 0
    private var _inFlightAudio = 0
    private var _maxInFlightVideo = 16
    private var _maxInFlightAudio = 64
    /// Backpressure caps so a stalled socket cannot accumulate unbounded media buffers.
    public var maxInFlightVideo: Int {
        get { lock.withLock { _maxInFlightVideo } }
        set { lock.withLock { _maxInFlightVideo = newValue } }
    }
    public var maxInFlightAudio: Int {
        get { lock.withLock { _maxInFlightAudio } }
        set { lock.withLock { _maxInFlightAudio = newValue } }
    }

    public init(url: URL) { self.url = url }

    deinit {
        close()
    }

    /// Ephemeral session configuration. Loopback brain sockets bypass system
    /// proxies (matching `BrainProcess.probe` and Python `ws_proxy`); remote
    /// sockets keep the system proxy.
    static func sessionConfiguration(for url: URL) -> URLSessionConfiguration {
        let config = URLSessionConfiguration.ephemeral
        if let host = url.host {
            let trimmed = host.hasSuffix(".") ? String(host.dropLast()) : host
            if Disclosure.isLoopback(host: trimmed) {
                config.connectionProxyDictionary = [:]
            }
        }
        return config
    }

    public func connect() {
        guard BrainLaunch.sessionURL(url.absoluteString) != nil else {
            DispatchQueue.main.async { [weak self] in
                self?.onClose?("Remote brain connections must use wss:// (cleartext ws:// is allowed on loopback only)")
            }
            return
        }
        let proxy = WeakDelegateProxy(owner: self)
        let (oldTask, oldSession, newTask) = lock.withLock { () -> (URLSessionWebSocketTask?, URLSession?, URLSessionWebSocketTask) in
            let oldTask = task
            let oldSession = session
            _isOpen = false
            _inFlightVideo = 0
            _inFlightAudio = 0
            let s = URLSession(configuration: Self.sessionConfiguration(for: url), delegate: proxy, delegateQueue: nil)
            let t = s.webSocketTask(with: url)
            t.maximumMessageSize = 16 << 20
            session = s
            task = t
            return (oldTask, oldSession, t)
        }
        oldTask?.cancel(with: .normalClosure, reason: nil)
        oldSession?.invalidateAndCancel()
        newTask.resume()
        receive(on: newTask)
    }

    public func close() {
        let (t, s) = lock.withLock { () -> (URLSessionWebSocketTask?, URLSession?) in
            let t = task
            let s = session
            task = nil
            session = nil
            _isOpen = false
            return (t, s)
        }
        t?.cancel(with: .normalClosure, reason: nil)
        s?.invalidateAndCancel()
    }

    private var _sentTap: ((Envelope) -> Void)?
    private var _mediaTap: ((MediaFrame) -> Void)?
    private var _mediaSender: ((MediaFrame, @escaping (Error?) -> Void) -> Void)?

    /// Tests read outgoing events here (no socket needed).
    var sentTap: ((Envelope) -> Void)? {
        get { lock.withLock { _sentTap } }
        set { lock.withLock { _sentTap = newValue } }
    }
    /// Tests read outgoing media frames here when no live WebSocket task is attached.
    var mediaTap: ((MediaFrame) -> Void)? {
        get { lock.withLock { _mediaTap } }
        set { lock.withLock { _mediaTap = newValue } }
    }
    /// Tests can simulate an async in-flight transport (including backpressure) without a real socket.
    var mediaSender: ((MediaFrame, @escaping (Error?) -> Void) -> Void)? {
        get { lock.withLock { _mediaSender } }
        set { lock.withLock { _mediaSender = newValue } }
    }

    public func send(_ env: Envelope) {
        send(env, onSent: nil)
    }

    func send(_ env: Envelope, onSent: (() -> Void)?) {
        guard let text = try? env.encoded() else { return }
        sendTextFrame(text, event: env, onSent: onSent)
    }

    func send(elements: AXElements, session: String?, ts: Double) {
        guard let text = try? Envelope.encodedElements(elements, session: session, ts: ts) else { return }
        sendTextFrame(text)
    }

    private func sendTextFrame(_ text: String, event: Envelope? = nil, onSent: (() -> Void)? = nil) {
        let (t, tap): (URLSessionWebSocketTask?, ((Envelope) -> Void)?) = lock.withLock {
            _sentEvents += 1
            return (task, _sentTap)
        }
        if let tap, let captured = event ?? (try? Envelope.decode(text)) { tap(captured) }
        guard let t else {
            if tap != nil { onSent?() } // Offline test transport.
            return
        }
        t.send(.string(text)) { [weak self] err in
            if let err {
                self?.closed("send failed: \(err.localizedDescription)", for: t)
            } else if let onSent {
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.lock.withLock({ self.task === t }) else { return }
                    onSent()
                }
            }
        }
    }

    /// Enqueues a binary media frame on the active WebSocket task.
    /// Returns `true` only when the frame was accepted into the transport queue;
    /// returns `false` (without incrementing `sentFrames`) when no socket task is
    /// connected or when the in-flight backpressure cap is reached.
    @discardableResult
    public func send(media: MediaFrame, completion: ((Bool) -> Void)? = nil) -> Bool {
        let isVideo = media.kind == .jpeg || media.kind == .displaySegment
        enum DispatchPlan {
            case rejected
            case live(URLSessionWebSocketTask, ((MediaFrame) -> Void)?)
            case customSender((MediaFrame, @escaping (Error?) -> Void) -> Void, ((MediaFrame) -> Void)?)
            case offlineTap((MediaFrame) -> Void)
        }
        let plan: DispatchPlan = lock.withLock {
            if let activeTask = task {
                if isVideo {
                    guard _inFlightVideo < _maxInFlightVideo else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightVideo += 1
                } else {
                    guard _inFlightAudio < _maxInFlightAudio else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightAudio += 1
                }
                _sentFrames += 1
                return .live(activeTask, _mediaTap)
            }
            if let sender = _mediaSender {
                if isVideo {
                    guard _inFlightVideo < _maxInFlightVideo else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightVideo += 1
                } else {
                    guard _inFlightAudio < _maxInFlightAudio else {
                        _droppedFrames += 1
                        return .rejected
                    }
                    _inFlightAudio += 1
                }
                _sentFrames += 1
                return .customSender(sender, _mediaTap)
            }
            if let tap = _mediaTap {
                if isVideo {
                    guard _inFlightVideo < _maxInFlightVideo else {
                        _droppedFrames += 1
                        return .rejected
                    }
                } else {
                    guard _inFlightAudio < _maxInFlightAudio else {
                        _droppedFrames += 1
                        return .rejected
                    }
                }
                _sentFrames += 1
                return .offlineTap(tap)
            }
            // No live socket (`task == nil`): do not increment `_sentFrames`.
            return .rejected
        }
        switch plan {
        case .rejected:
            completion?(false)
            return false
        case .offlineTap(let tap):
            tap(media)
            completion?(true)
            return true
        case .customSender(let sender, let tap):
            tap?(media)
            sender(media) { [weak self] err in
                self?.lock.withLock {
                    if isVideo { self?._inFlightVideo = max(0, (self?._inFlightVideo ?? 0) - 1) }
                    else { self?._inFlightAudio = max(0, (self?._inFlightAudio ?? 0) - 1) }
                }
                completion?(err == nil)
            }
            return true
        case .live(let t, let tap):
            tap?(media)
            t.send(.data(media.encoded())) { [weak self] err in
                if let self {
                    self.lock.withLock {
                        if self.task === t {
                            if isVideo { self._inFlightVideo = max(0, self._inFlightVideo - 1) }
                            else { self._inFlightAudio = max(0, self._inFlightAudio - 1) }
                        }
                    }
                    if let err { self.closed("send failed: \(err.localizedDescription)", for: t) }
                }
                completion?(err == nil)
            }
            return true
        }
    }

    func receive(on t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case .failure(let e):
                self.closed(e.localizedDescription, for: t)
            case .success(let msg):
                if case .string(let s) = msg, let env = try? Envelope.decode(s) {
                    DispatchQueue.main.async { [weak self] in
                        guard let self else { return }
                        let handler = self.lock.withLock { () -> ((Envelope) -> Void)? in
                            guard self.task === t else { return nil }
                            return self._onEvent
                        }
                        handler?(env)
                    }
                } else if case .data(let d) = msg, let m = try? MediaFrame.decode(d) {
                    DispatchQueue.main.async { [weak self] in
                        guard let self else { return }
                        let handler = self.lock.withLock { () -> ((MediaFrame) -> Void)? in
                            guard self.task === t else { return nil }
                            return self._onMedia
                        }
                        handler?(m)
                    }
                }
                if self.lock.withLock({ self.task === t }) { self.receive(on: t) }
            }
        }
    }

    func closed(_ why: String, for activeTask: URLSessionWebSocketTask? = nil) {
        let (fire, s) = lock.withLock { () -> (Bool, URLSession?) in
            if let activeTask, task !== activeTask { return (false, nil) }
            guard _isOpen || task != nil else { return (false, nil) }
            _isOpen = false
            task = nil
            let old = session
            session = nil
            return (true, old)
        }
        guard fire else { return }
        s?.invalidateAndCancel()
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            let handler = self.lock.withLock { () -> ((String) -> Void)? in
                guard self.task == nil else { return nil }
                return self._onClose
            }
            handler?(why)
        }
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        let opened = lock.withLock { () -> Bool in
            guard task === webSocketTask else { return false }
            _isOpen = true
            return true
        }
        guard opened else { return }
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            let handler = self.lock.withLock { () -> (() -> Void)? in
                guard self.task === webSocketTask else { return nil }
                return self._onOpen
            }
            handler?()
        }
    }

    public func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                           didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?)
    {
        let r = reason.map { String(decoding: $0, as: UTF8.self) } ?? ""
        closed("closed (\(closeCode.rawValue))\(r.isEmpty ? "" : ": " + r)", for: webSocketTask)
    }
}
