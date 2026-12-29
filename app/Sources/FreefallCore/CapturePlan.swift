import Foundation

/// Single-screen capture mode. Only whole-display sharing is supported.
public enum CaptureMode: String, Codable, CaseIterable, Sendable {
    case screen

    public static let defaultMode: CaptureMode = .screen

    public static func resolve(_ raw: String?) -> CaptureMode? {
        if let raw { return CaptureMode(rawValue: raw) }
        return defaultMode
    }
}

/// Pure frame geometry helpers for single-screen capture and AX window rects.
public enum CaptureSource: String, Equatable, Sendable {
    /// Whole selected display (minus StarDive's own windows).
    case display

    /// Frame-pixel rectangles [x, y, w, h] of windows (Quartz global points),
    /// clipped to the shared display frame. Windows on other displays are dropped.
    public static func maskRects(windows: [(x: Double, y: Double, w: Double, h: Double)], mapping m: Mapping) -> [[Int]] {
        let d = m.display
        var out: [[Int]] = []
        for r in windows {
            let x0 = max(r.x, d.x), y0 = max(r.y, d.y)
            let x1 = min(r.x + r.w, d.x + d.widthPt), y1 = min(r.y + r.h, d.y + d.heightPt)
            guard x1 > x0, y1 > y0 else { continue }
            let sx = Double(m.shotW) / d.widthPt, sy = Double(m.shotH) / d.heightPt
            let px = Int(((x0 - d.x) * sx).rounded(.down)), py = Int(((y0 - d.y) * sy).rounded(.down))
            let pw = min(m.shotW - px, Int(((x1 - x0) * sx).rounded(.up)))
            let ph = min(m.shotH - py, Int(((y1 - y0) * sy).rounded(.up)))
            if pw > 0, ph > 0 { out.append([px, py, pw, ph]) }
        }
        return out
    }
}

/// A process instance: pid plus kernel start time. A pid alone can be reused
/// by an unrelated app after the target exits; the start time cannot.
public struct ProcessIdentity: Hashable, Sendable {
    public var pid: Int32
    public var startSec: Int
    public var startUsec: Int
    public init(pid: Int32, startSec: Int, startUsec: Int) {
        self.pid = pid
        self.startSec = startSec
        self.startUsec = startUsec
    }

    /// True while the bound process is still the one running under that pid.
    public static func stillBound(_ bound: ProcessIdentity, current: ProcessIdentity?) -> Bool {
        current == bound
    }
}
