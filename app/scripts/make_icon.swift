#!/usr/bin/env swift
// From the repository root: swift app/scripts/make_icon.swift --all
// Renders the native macOS iconset, the Windows multi-resolution icon, a
// freedesktop SVG, WiX installer artwork, transparent in-app marks, and a
// 512 px preview using the adaptive indigo-violet StarDive emblem.
// No network or third-party renderer.
import AppKit
import CoreGraphics
import Foundation

let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
let args = CommandLine.arguments.dropFirst()
let outURL = args.first(where: { !$0.hasPrefix("-") }).map { URL(fileURLWithPath: $0) }
    ?? root.appendingPathComponent("app/Resources/AppIcon.icns")
let cs = CGColorSpace(name: CGColorSpace.sRGB)!
func color(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(colorSpace: cs, components: [CGFloat((hex >> 16) & 255) / 255, CGFloat((hex >> 8) & 255) / 255,
                                        CGFloat(hex & 255) / 255, alpha])!
}
func tile(in box: CGRect) -> CGPath {
    let shape = CGMutablePath()
    func rounded(_ component: Double) -> Double { pow(abs(component), 0.46) * (component < 0 ? -1 : 1) }
    for i in 0...320 {
        let angle = 2 * Double.pi * Double(i) / 320
        let p = CGPoint(x: box.midX + box.width/2 * rounded(cos(angle)),
                        y: box.midY + box.height/2 * rounded(sin(angle)))
        if i == 0 { shape.move(to: p) } else { shape.addLine(to: p) }
    }
    shape.closeSubpath()
    return shape
}

/// StarDive emblem body paths in original viewBox (16, 38, 524, 524) Y-down coordinates.
func starDiveBodyPath() -> CGPath {
    let path = CGMutablePath()
    func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x, y: y) }
    path.move(to: p(476, 187))
    path.addCurve(to: p(278, 74), control1: p(432, 111), control2: p(355, 75))
    path.addCurve(to: p(52, 299), control1: p(153, 75), control2: p(52, 176))
    path.addCurve(to: p(68, 379), control1: p(53, 328), control2: p(58, 353))
    path.addCurve(to: p(106, 347), control1: p(82, 367), control2: p(94, 358))
    path.addCurve(to: p(96, 310), control1: p(99, 335), control2: p(96, 322))
    path.addCurve(to: p(304, 96), control1: p(97, 193), control2: p(187, 96))
    path.addCurve(to: p(476, 187), control1: p(371, 96), control2: p(433, 126))
    path.closeSubpath()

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

func starDiveStarPath() -> CGPath {
    let path = CGMutablePath()
    func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x, y: y) }
    path.move(to: p(412, 162.4))
    path.addCurve(to: p(453.6, 204), control1: p(412, 185.696), control2: p(430.304, 204))
    path.addCurve(to: p(412, 245.6), control1: p(430.304, 204), control2: p(412, 222.304))
    path.addCurve(to: p(370.4, 204), control1: p(412, 222.304), control2: p(393.696, 204))
    path.addCurve(to: p(412, 162.4), control1: p(393.696, 204), control2: p(412, 185.696))
    path.closeSubpath()
    return path
}

let bodyPath = starDiveBodyPath()
let starPath = starDiveStarPath()

func drawGradientEmblem(in context: CGContext, box: CGRect) {
    let scale = min(box.width, box.height) / 524
    let ox = box.midX - 278 * scale
    let oy = box.midY - 300 * scale
    context.saveGState()
    context.translateBy(x: ox, y: oy)
    context.scaleBy(x: scale, y: scale)

    context.saveGState()
    context.addPath(bodyPath)
    context.clip()
    let inkGrad = CGGradient(
        colorsSpace: cs,
        colors: [color(0x5776C0), color(0x4456A1), color(0x514283)] as CFArray,
        locations: [0, 0.5, 1]
    )!
    context.drawLinearGradient(
        inkGrad,
        start: CGPoint(x: 111, y: 81),
        end: CGPoint(x: 426, y: 503),
        options: [.drawsBeforeStartLocation, .drawsAfterEndLocation]
    )
    context.restoreGState()

    context.setFillColor(color(0x596BD0))
    context.addPath(starPath)
    context.fillPath()
    context.restoreGState()
}

/// Pearl-white squircle OS app bundle icon carrying the indigo-violet gradient emblem.
func icon(at pixels: Int) -> Data {
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    let context = NSGraphicsContext(bitmapImageRep: rep)!.cgContext
    let p = CGFloat(pixels)
    context.setShouldAntialias(true)
    context.interpolationQuality = .high
    context.translateBy(x: 0, y: p)
    context.scaleBy(x: p / 1024, y: -p / 1024)
    let small = pixels < 64
    let pad: CGFloat = small ? 60 : 96
    let frame = CGRect(x: pad, y: pad, width: 1024 - 2*pad, height: 1024 - 2*pad)
    let shape = tile(in: frame)

    context.saveGState()
    context.setShadow(offset: CGSize(width: 0, height: -p * 0.014), blur: p * 0.024, color: color(0x262949, 0.20))
    context.setFillColor(color(0xFAFBFF))
    context.addPath(shape)
    context.fillPath()
    context.restoreGState()

    context.saveGState()
    context.addPath(shape)
    context.clip()
    let base = CGGradient(colorsSpace: cs, colors: [color(0xFFFFFF), color(0xF6F7FE), color(0xECEEFB)] as CFArray,
                          locations: [0, 0.56, 1])!
    context.drawLinearGradient(base, start: .init(x: 200, y: 96), end: .init(x: 824, y: 940),
                               options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
    if !small {
        let glow = CGGradient(colorsSpace: cs, colors: [color(0x8899FF, 0.14), color(0x8899FF, 0.0)] as CFArray,
                              locations: [0, 1])!
        context.drawRadialGradient(glow, startCenter: .init(x: 740, y: 220), startRadius: 0,
                                   endCenter: .init(x: 740, y: 220), endRadius: 480, options: [])
    }
    let glyphSide: CGFloat = small ? 720 : 620
    let glyphBox = CGRect(x: (1024 - glyphSide) / 2, y: (1024 - glyphSide) / 2, width: glyphSide, height: glyphSide)
    drawGradientEmblem(in: context, box: glyphBox)
    context.restoreGState()

    context.addPath(shape)
    context.setStrokeColor(color(0x5763A8, small ? 0.24 : 0.20))
    context.setLineWidth(max(2.0, 380 / p))
    context.strokePath()
    return rep.representation(using: .png, properties: [:])!
}

/// Pure transparent-background adaptive emblem PNG (zero square box) for in-app UI & repo mark.
func transparentMark(at pixels: Int) -> Data {
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    let context = NSGraphicsContext(bitmapImageRep: rep)!.cgContext
    let p = CGFloat(pixels)
    context.setShouldAntialias(true)
    context.interpolationQuality = .high
    context.translateBy(x: 0, y: p)
    context.scaleBy(x: 1, y: -1)
    let pad = p * 0.03
    drawGradientEmblem(in: context, box: CGRect(x: pad, y: pad, width: p - 2 * pad, height: p - 2 * pad))
    return rep.representation(using: .png, properties: [:])!
}

let fm = FileManager.default
let tmp = fm.temporaryDirectory.appendingPathComponent("StarDive-\(UUID().uuidString).iconset")
try fm.createDirectory(at: tmp, withIntermediateDirectories: true)
defer { try? fm.removeItem(at: tmp) }
var images = [Int:Data]()
for px in [16,24,32,48,64,128,256,512,1024] { images[px] = icon(at: px) }
for pt in [16,32,128,256,512] {
    for factor in [1,2] {
        let name = "icon_\(pt)x\(pt)" + (factor == 2 ? "@2x" : "") + ".png"
        try images[pt * factor]!.write(to: tmp.appendingPathComponent(name))
    }
}
try fm.createDirectory(at: outURL.deletingLastPathComponent(), withIntermediateDirectories: true)
let proc = Process()
proc.executableURL = URL(fileURLWithPath: "/usr/bin/iconutil")
proc.arguments = ["-c", "icns", tmp.path, "-o", outURL.path]
try proc.run()
proc.waitUntilExit()
guard proc.terminationStatus == 0 else { fatalError("iconutil failed with \(proc.terminationStatus)") }
print("Wrote \(outURL.path)")

if args.contains("--all") {
    let sizes = [16,24,32,48,64,128,256]
    var ico = Data()
    func append(_ n: Int, count: Int = 2) {
        for i in 0..<count { ico.append(UInt8(truncatingIfNeeded: n >> (i * 8))) }
    }
    append(0); append(1); append(sizes.count)
    var offset = 6 + 16 * sizes.count
    for px in sizes {
        let data = images[px]!
        append(px, count: 1); append(px, count: 1); append(0)
        append(1); append(32); append(data.count, count: 4); append(offset, count: 4)
        offset += data.count
    }
    for px in sizes { ico.append(images[px]!) }
    try ico.write(to: root.appendingPathComponent("clients/windows/packaging/StarDive.ico"))
    try ico.write(to: root.appendingPathComponent("clients/windows-app/src-tauri/icon.ico"))
    try transparentMark(at: 512).write(to: root.appendingPathComponent("assets/stardive-mark.png"))
    try transparentMark(at: 128).write(to: root.appendingPathComponent("clients/windows-app/ui/mark.png"))
    let svg = ##"""
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="16 38 524 524" width="128" height="128">
      <title>StarDive</title>
      <defs>
        <linearGradient id="sd-ink" gradientUnits="userSpaceOnUse" x1="111" y1="81" x2="426" y2="503">
          <stop stop-color="#5776c0"/>
          <stop offset=".5" stop-color="#4456a1"/>
          <stop offset="1" stop-color="#514283"/>
        </linearGradient>
      </defs>
      <g fill="url(#sd-ink)">
        <path d="M476 187C432 111 355 75 278 74 153 75 52 176 52 299 53 328 58 353 68 379 82 367 94 358 106 347 99 335 96 322 96 310 97 193 187 96 304 96 371 96 433 126 476 187Z"/>
        <path d="M313 266C325 280 333 295 344 307 351 318 361 314 371 309 409 284 449 256 487 231 498 256 504 283 503 311 503 432 396 526 278 527 219 527 167 501 118 463 160 493 200 506 249 506 349 504 448 435 441 324 441 315 432 319 426 322 400 340 374 361 344 375 319 380 293 347 278 330 290 308 302 288 313 266Z"/>
        <path d="M83 416C107 398 130 384 149 360 185 310 220 253 253 200 257 191 258 187 249 183 239 183 231 181 220 181 217 180 216 173 220 173 255 169 290 167 326 163 344 161 336 185 330 193 286 267 235 336 185 406 167 430 138 444 109 450 104 444 100 438 96 432.5 91 426 88 421 83 416Z"/>
      </g>
      <path fill="#596bd0" d="M412 162.4C412 185.696 430.304 204 453.6 204C430.304 204 412 222.304 412 245.6C412 222.304 393.696 204 370.4 204C393.696 204 412 185.696 412 162.4Z"/>
    </svg>
    """##
    try (svg + "\n").write(to: root.appendingPathComponent("clients/linux/packaging/stardive.svg"), atomically: true, encoding: .utf8)
}
if let output = ProcessInfo.processInfo.environment["STARDIVE_ICON_PREVIEW"]
    ?? ProcessInfo.processInfo.environment["SEEDDIVE_ICON_PREVIEW"]
    ?? ProcessInfo.processInfo.environment["FREEFALL_ICON_PREVIEW"] {
    try images[512]!.write(to: URL(fileURLWithPath: output), options: .atomic)
}

// WiX displays these without scaling at 96 dpi. Keep the built-in title,
// license and navigation regions empty. These are uncompressed 24-bit BMPs.
func installerArtwork(banner: Bool) throws {
    let width = 493
    let height = banner ? 58 : 312
    let stride = width * 4
    let cg = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: stride, space: cs,
                       bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    cg.setFillColor(color(0xFFFFFF))
    cg.fill(CGRect(x: 0, y: 0, width: width, height: height))
    cg.interpolationQuality = .high
    let center = CGPoint(x: banner ? 456 : 79, y: banner ? 29 : 169)
    let area = CGRect(x: banner ? 324 : 0, y: 0, width: 169, height: height)
    let tint = CGGradient(colorsSpace: cs, colors: [color(0xFFFFFF), color(0xF5F6FE), color(0xECEEFB)] as CFArray,
                          locations: [0, 0.55, 1])!
    cg.saveGState()
    cg.clip(to: area)
    cg.drawLinearGradient(tint,
                          start: CGPoint(x: banner ? 324 : 169, y: Double(height) * 0.3),
                          end: CGPoint(x: banner ? 493 : 0, y: Double(height) * 0.3), options: [])
    cg.saveGState()
    cg.translateBy(x: center.x, y: center.y)
    cg.rotate(by: .pi / 5)
    for i in 0..<4 {
        let radius = CGFloat(banner ? 36 + i * 11 : 78 + i * 23)
        cg.setLineWidth(0.65)
        cg.setStrokeColor(color(0x5763A8, 0.16))
        cg.strokeEllipse(in: CGRect(x: -radius, y: -radius * 0.68, width: 2 * radius, height: radius * 1.36))
    }
    cg.restoreGState()
    let side: CGFloat = banner ? 44 : 120
    cg.saveGState()
    cg.translateBy(x: 0, y: CGFloat(height))
    cg.scaleBy(x: 1, y: -1)
    let flippedY = CGFloat(height) - center.y
    drawGradientEmblem(in: cg, box: CGRect(x: center.x - side / 2, y: flippedY - side / 2, width: side, height: side))
    cg.restoreGState()
    cg.restoreGState()
    let padded = (width * 3 + 3) & ~3
    var bmp = Data([0x42, 0x4d])
    func number(_ value: Int, _ length: Int = 4) {
        for byte in 0..<length { bmp.append(UInt8(truncatingIfNeeded: value >> (8 * byte))) }
    }
    number(54 + padded * height); number(0); number(54)
    number(40); number(width); number(height); number(1,2); number(24,2); number(0)
    number(padded * height); number(3780); number(3780); number(0); number(0)
    let rgba = cg.data!.bindMemory(to: UInt8.self, capacity: stride * height)
    for row in (0..<height).reversed() {
        for x in 0..<width {
            let i = row * stride + x * 4
            bmp.append(rgba[i + 2])
            bmp.append(rgba[i + 1])
            bmp.append(rgba[i])
        }
        for _ in (width * 3)..<padded { bmp.append(0) }
    }
    let name = banner ? "StarDiveBanner.bmp" : "StarDiveDialog.bmp"
    try bmp.write(to: root.appendingPathComponent("clients/windows/packaging/" + name), options: .atomic)
}

if args.contains("--all") {
    try installerArtwork(banner: true)
    try installerArtwork(banner: false)
}
