import AppKit
import FreefallCore
import SwiftUI

/// The open arc is repeated through half a turn around the focus point.
/// Keep the eye of the mark open even in the 16 pt menu-bar variant.
public struct SeedOrbit: Shape {
    public init() {}
    public func path(in r: CGRect) -> Path {
        let k = min(r.width, r.height) / 100
        func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: r.midX + (x-50) * k, y: r.midY + (y-50) * k)
        }
        var path = Path()
        path.move(to: p(18, 62))
        path.addCurve(to: p(45, 6), control1: p(8, 36), control2: p(21, 15))
        path.addCurve(to: p(85, 35), control1: p(65, -1), control2: p(83, 11))
        path.addCurve(to: p(79, 38), control1: p(86, 39), control2: p(83, 40))
        path.addCurve(to: p(24, 61), control1: p(54, 20), control2: p(28, 36))
        path.addCurve(to: p(18, 62), control1: p(23, 66), control2: p(20, 67))
        path.closeSubpath()
        return path
    }
}

/// StarDive / Starixs outer body paths (viewBox 16 38 524 524), matching the
/// transparent adaptive brand mark shared across websites and desktop clients.
public struct StarixsEmblemBody: Shape {
    public init() {}
    public func path(in r: CGRect) -> Path {
        let k = min(r.width, r.height) / 524
        let ox = r.midX - 278 * k
        let oy = r.midY - 300 * k
        func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: ox + x * k, y: oy + y * k)
        }
        var path = Path()
        // Upper-left crescent arc
        path.move(to: p(476, 187))
        path.addCurve(to: p(278, 74), control1: p(432, 111), control2: p(355, 75))
        path.addCurve(to: p(52, 299), control1: p(153, 75), control2: p(52, 176))
        path.addCurve(to: p(68, 379), control1: p(53, 328), control2: p(58, 353))
        path.addCurve(to: p(106, 347), control1: p(82, 367), control2: p(94, 358))
        path.addCurve(to: p(96, 310), control1: p(99, 335), control2: p(96, 322))
        path.addCurve(to: p(304, 96), control1: p(97, 193), control2: p(187, 96))
        path.addCurve(to: p(476, 187), control1: p(371, 96), control2: p(433, 126))
        path.closeSubpath()

        // Lower-right wave and outer rim
        path.move(to: p(313, 266))
        path.addCurve(to: p(344, 307), control1: p(325, 280), control2: p(333, 295))
        path.addCurve(to: p(371, 309), control1: p(351, 318), control2: p(361, 314))
        path.addCurve(to: p(487, 231), control1: p(409, 284), control2: p(449, 256))
        path.addCurve(to: p(503, 311), control1: p(498, 256), control2: p(504, 283))
        path.addCurve(to: p(278, 527), control1: p(503, 432), control2: p(396, 526))
        path.addCurve(to: p(118, 463), control1: p(219, 527), control2: p(167, 501))
        path.addCurve(to: p(249, 506), control1: p(160, 493), control2: p(200, 506))
        path.addCurve(to: p(441, 324), control1: p(349, 504), control2: p(448, 435))
        path.addCurve(to: p(426, 322), control1: p(441, 315), control2: p(432, 319))
        path.addCurve(to: p(344, 375), control1: p(400, 340), control2: p(374, 361))
        path.addCurve(to: p(278, 330), control1: p(319, 380), control2: p(293, 347))
        path.addCurve(to: p(313, 266), control1: p(290, 308), control2: p(302, 288))
        path.closeSubpath()

        // Rising diagonal stroke
        path.move(to: p(83, 416))
        path.addCurve(to: p(149, 360), control1: p(107, 398), control2: p(130, 384))
        path.addCurve(to: p(253, 200), control1: p(185, 310), control2: p(220, 253))
        path.addCurve(to: p(249, 183), control1: p(257, 191), control2: p(258, 187))
        path.addCurve(to: p(220, 181), control1: p(239, 183), control2: p(231, 181))
        path.addCurve(to: p(220, 173), control1: p(217, 180), control2: p(216, 173))
        path.addCurve(to: p(326, 163), control1: p(255, 169), control2: p(290, 167))
        path.addCurve(to: p(330, 193), control1: p(344, 161), control2: p(336, 185))
        path.addCurve(to: p(185, 406), control1: p(286, 267), control2: p(235, 336))
        path.addCurve(to: p(109, 450), control1: p(167, 430), control2: p(138, 444))
        path.addCurve(to: p(96, 432.5), control1: p(104, 444), control2: p(100, 438))
        path.addCurve(to: p(83, 416), control1: p(91, 426), control2: p(88, 421))
        path.closeSubpath()
        return path
    }
}

/// Four-pointed star highlight inside the StarDive / Starixs emblem (viewBox 16 38 524 524).
public struct StarixsEmblemStar: Shape {
    public init() {}
    public func path(in r: CGRect) -> Path {
        let k = min(r.width, r.height) / 524
        let ox = r.midX - 278 * k
        let oy = r.midY - 300 * k
        func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: ox + x * k, y: oy + y * k)
        }
        var path = Path()
        path.move(to: p(412, 162.4))
        path.addCurve(to: p(453.6, 204), control1: p(412, 185.696), control2: p(430.304, 204))
        path.addCurve(to: p(412, 245.6), control1: p(430.304, 204), control2: p(412, 222.304))
        path.addCurve(to: p(370.4, 204), control1: p(412, 222.304), control2: p(393.696, 204))
        path.addCurve(to: p(412, 162.4), control1: p(393.696, 204), control2: p(412, 185.696))
        path.closeSubpath()
        return path
    }
}

/// The official Starixs / StarDive emblem (union of body + 4-pointed star),
/// used across the app mark, menu bar icon, rose morph, and canvas annotations.
public struct StarixsEmblem: Shape {
    public init() {}
    public func path(in r: CGRect) -> Path {
        var path = StarixsEmblemBody().path(in: r)
        path.addPath(StarixsEmblemStar().path(in: r))
        return path
    }
}

/// Pre-sampled clockwise outer rim for the subtle 10-second orbiting brand comet trace.
private enum BrandRimSampler {
    struct Cubic {
        let p0, c1, c2, p3: CGPoint
        func at(_ t: CGFloat) -> CGPoint {
            let u = 1 - t
            let x = u*u*u*p0.x + 3*u*u*t*c1.x + 3*u*t*t*c2.x + t*t*t*p3.x
            let y = u*u*u*p0.y + 3*u*u*t*c1.y + 3*u*t*t*c2.y + t*t*t*p3.y
            return CGPoint(x: x, y: y)
        }
    }

    static let points: [CGPoint] = {
        let segments: [Cubic] = [
            Cubic(p0: .init(x: 278, y: 74), c1: .init(x: 355, y: 75), c2: .init(x: 432, y: 111), p3: .init(x: 476, y: 187)),
            Cubic(p0: .init(x: 476, y: 187), c1: .init(x: 484, y: 201), c2: .init(x: 482, y: 219), p3: .init(x: 487, y: 231)),
            Cubic(p0: .init(x: 487, y: 231), c1: .init(x: 498, y: 256), c2: .init(x: 504, y: 283), p3: .init(x: 503, y: 311)),
            Cubic(p0: .init(x: 503, y: 311), c1: .init(x: 503, y: 432), c2: .init(x: 396, y: 526), p3: .init(x: 278, y: 527)),
            Cubic(p0: .init(x: 278, y: 527), c1: .init(x: 219, y: 527), c2: .init(x: 167, y: 501), p3: .init(x: 118, y: 463)),
            Cubic(p0: .init(x: 118, y: 463), c1: .init(x: 98, y: 447), c2: .init(x: 79, y: 407), p3: .init(x: 68, y: 379)),
            Cubic(p0: .init(x: 68, y: 379), c1: .init(x: 58, y: 353), c2: .init(x: 53, y: 328), p3: .init(x: 52, y: 299)),
            Cubic(p0: .init(x: 52, y: 299), c1: .init(x: 52, y: 176), c2: .init(x: 153, y: 75), p3: .init(x: 278, y: 74)),
        ]
        var raw: [CGPoint] = []
        for seg in segments {
            for s in 0..<32 {
                raw.append(seg.at(CGFloat(s) / 32))
            }
        }
        var dists: [CGFloat] = [0]
        for i in 0..<raw.count {
            let a = raw[i], b = raw[(i + 1) % raw.count]
            dists.append(dists[i] + hypot(b.x - a.x, b.y - a.y))
        }
        let total = max(1, dists.last ?? 1)
        let count = 240
        var out: [CGPoint] = []
        out.reserveCapacity(count)
        var idx = 0
        for i in 0..<count {
            let target = CGFloat(i) / CGFloat(count) * total
            while idx + 1 < raw.count && dists[idx + 1] <= target { idx += 1 }
            let span = max(1e-6, dists[idx + 1] - dists[idx])
            let t = (target - dists[idx]) / span
            let a = raw[idx], b = raw[(idx + 1) % raw.count]
            out.append(CGPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t))
        }
        return out
    }()

    static func sample(_ dist: Double, in rect: CGRect) -> CGPoint {
        let count = points.count
        let wrapped = ((dist.truncatingRemainder(dividingBy: 1)) + 1).truncatingRemainder(dividingBy: 1)
        let pos = wrapped * Double(count)
        let i = Int(pos) % count
        let frac = CGFloat(pos - floor(pos))
        let a = points[i]
        let b = points[(i + 1) % count]
        let x = a.x + (b.x - a.x) * frac
        let y = a.y + (b.y - a.y) * frac
        let k = min(rect.width, rect.height) / 524
        let ox = rect.midX - 278 * k
        let oy = rect.midY - 300 * k
        return CGPoint(x: ox + x * k, y: oy + y * k)
    }
}

public struct SeedMark: View {
    public var size: CGFloat
    public var monochrome: Bool
    public var animated: Bool
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    public init(size: CGFloat = 22, monochrome: Bool = false, animated: Bool = false) {
        self.size = size
        self.monochrome = monochrome
        self.animated = animated
    }

    public static func emblemPath(in rect: CGRect) -> Path {
        StarixsEmblem().path(in: rect)
    }

    private var bodyGradient: LinearGradient {
        let colors: [Color] = colorScheme == .dark
            ? [Color(nsColor: NSColor(hex: 0x8FB4FF)),
               Color(nsColor: NSColor(hex: 0x7C96F2)),
               Color(nsColor: NSColor(hex: 0xA894FF))]
            : [Color(nsColor: NSColor(hex: 0x5776C0)),
               Color(nsColor: NSColor(hex: 0x4456A1)),
               Color(nsColor: NSColor(hex: 0x514283))]
        return LinearGradient(colors: colors,
                              startPoint: UnitPoint(x: 0.181, y: 0.082),
                              endPoint: UnitPoint(x: 0.782, y: 0.887))
    }

    private var starColor: Color {
        colorScheme == .dark
            ? Color(nsColor: NSColor(hex: 0xB4C6FF))
            : Color(nsColor: NSColor(hex: 0x596BD0))
    }

    public var body: some View {
        ZStack {
            if monochrome {
                StarixsEmblem()
            } else {
                StarixsEmblemBody()
                    .fill(bodyGradient)
                StarixsEmblemStar()
                    .fill(starColor)
                if animated && !reducedMotion && !Theme.Motion.reduce {
                    TimelineView(.animation(minimumInterval: 1 / 60)) { tick in
                        Canvas { ctx, sz in
                            let rect = CGRect(origin: .zero, size: sz)
                            let scale = min(sz.width, sz.height) / 524
                            let t = (tick.date.timeIntervalSinceReferenceDate.truncatingRemainder(dividingBy: 10.0)) / 10.0 + 0.05
                            let pts = (0..<24).map { BrandRimSampler.sample(t - Double($0) / 288.0, in: rect) }
                            func strokeTail(_ slice: ArraySlice<CGPoint>, width: CGFloat, color: Color) {
                                guard slice.count >= 2 else { return }
                                var path = Path()
                                path.addLines(Array(slice))
                                ctx.stroke(path, with: .color(color),
                                           style: StrokeStyle(lineWidth: max(0.8, width * scale), lineCap: .round, lineJoin: .round))
                            }
                            strokeTail(pts.prefix(24), width: 21, color: Color(nsColor: NSColor(hex: 0x728DFF)).opacity(0.54))
                            strokeTail(pts.prefix(17), width: 12, color: Color(nsColor: NSColor(hex: 0x87CAFF)).opacity(0.98))
                            strokeTail(pts.prefix(9), width: 6, color: Color(nsColor: NSColor(hex: 0xF2FFFF)))
                            if let head = pts.first {
                                let auraR = max(2.2, 66 * scale)
                                let auraRect = CGRect(x: head.x - auraR, y: head.y - auraR, width: auraR * 2, height: auraR * 2)
                                ctx.fill(
                                    Path(ellipseIn: auraRect),
                                    with: .radialGradient(
                                        Gradient(stops: [
                                            .init(color: .white, location: 0),
                                            .init(color: Color(nsColor: NSColor(hex: 0xEBFAFF)), location: 0.18),
                                            .init(color: Color(nsColor: NSColor(hex: 0x80CFFF)), location: 0.32),
                                            .init(color: Color(nsColor: NSColor(hex: 0x567DFF)).opacity(0.68), location: 0.53),
                                            .init(color: Color(nsColor: NSColor(hex: 0x586BEA)).opacity(0), location: 1.0),
                                        ]),
                                        center: head,
                                        startRadius: 0,
                                        endRadius: auraR
                                    )
                                )
                                let dotR = max(1.0, 17 * scale)
                                let dotRect = CGRect(x: head.x - dotR, y: head.y - dotR, width: dotR * 2, height: dotR * 2)
                                ctx.fill(Path(ellipseIn: dotRect), with: .color(.white))
                                ctx.stroke(Path(ellipseIn: dotRect), with: .color(Color(nsColor: NSColor(hex: 0xB5E6FF))),
                                           lineWidth: max(0.5, 3 * scale))
                            }
                        }
                    }
                    .allowsHitTesting(false)
                }
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    public static func menuIcon(active: Bool) -> NSImage {
        let image = NSImage(size: NSSize(width: 18, height: 18), flipped: true) { _ in
            guard let ctx = NSGraphicsContext.current?.cgContext else { return false }
            ctx.setFillColor(NSColor.black.cgColor)
            let box = active ? CGRect(x: 0.5, y: 0.5, width: 15.5, height: 15.5) : CGRect(x: 1, y: 1, width: 16, height: 16)
            ctx.addPath(StarixsEmblem().path(in: box).cgPath)
            ctx.fillPath()
            if active {
                ctx.fillEllipse(in: CGRect(x: 13.6, y: 13.6, width: 3.6, height: 3.6))
            }
            return true
        }
        image.isTemplate = true
        return image
    }
}

public struct SeedWordmark: View {
    private let size: CGFloat
    private let animated: Bool
    public init(size: CGFloat = 20, animated: Bool = false) {
        self.size = size
        self.animated = animated
    }
    public var body: some View {
        HStack(spacing: size * 0.32) {
            SeedMark(size: size * 1.32, animated: animated)
            Text("StarDive").font(.custom("AvenirNext-DemiBold", size: size))
                .tracking(-size * 0.044)
                .foregroundStyle(Theme.Palette.ink)
        }.fixedSize().accessibilityElement(children: .combine)
    }
}
