import CoreGraphics
import CoreVideo
import Foundation
import Metal
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct MetalTileDiffTests {
    private static func makePixelBuffer(
        width: Int,
        height: Int,
        ioSurface: Bool,
        fill: (Int, Int) -> (r: UInt8, g: UInt8, b: UInt8)
    ) throws -> CVPixelBuffer {
        var attrs: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
            kCVPixelBufferWidthKey as String: width,
            kCVPixelBufferHeightKey as String: height,
            kCVPixelBufferMetalCompatibilityKey as String: true,
        ]
        if ioSurface {
            attrs[kCVPixelBufferIOSurfacePropertiesKey as String] = [:] as [String: Any]
        }
        var pb: CVPixelBuffer?
        let status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA, attrs as CFDictionary, &pb)
        try #require(status == kCVReturnSuccess)
        let buffer = try #require(pb)
        CVPixelBufferLockBaseAddress(buffer, [])
        defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
        let base = try #require(CVPixelBufferGetBaseAddress(buffer)).assumingMemoryBound(to: UInt8.self)
        let bpr = CVPixelBufferGetBytesPerRow(buffer)
        for y in 0..<height {
            let row = base + y * bpr
            for x in 0..<width {
                let c = fill(x, y)
                let o = x * 4
                row[o + 0] = c.b
                row[o + 1] = c.g
                row[o + 2] = c.r
                row[o + 3] = 255
            }
        }
        return buffer
    }

    @Test(arguments: [true, false])
    func metalAndCPUFallbackProduceBitIdenticalGridAndDiffRatios(ioSurface: Bool) throws {
        let width = 640
        let height = 400
        let pbA = try Self.makePixelBuffer(width: width, height: height, ioSurface: ioSurface) { x, y in
            (UInt8((x * 5 + y * 3) & 0xFF), UInt8((x * 2 ^ y * 7) & 0xFF), UInt8((x + y * 11) & 0xFF))
        }
        let pbB = try Self.makePixelBuffer(width: width, height: height, ioSurface: ioSurface) { x, y in
            if x >= 200 && x < 400 && y >= 100 && y < 250 {
                return (230, 30, 20)
            }
            return (UInt8((x * 5 + y * 3) & 0xFF), UInt8((x * 2 ^ y * 7) & 0xFF), UInt8((x + y * 11) & 0xFF))
        }

        let gpu = MetalTileDiffer()
        let cpu = MetalTileDiffer(forceCPU: true)
        if MTLCreateSystemDefaultDevice() != nil {
            #expect(gpu.usesMetal)
        }

        let r1GPU = try #require(gpu.compute(pbA, width: width, height: height))
        let r1CPU = try #require(cpu.compute(pbA, width: width, height: height))
        #expect(r1GPU.rgb == r1CPU.rgb)
        #expect(r1GPU.luma == r1CPU.luma)
        #expect(r1GPU.lumaChangeRatio == 1.0)
        #expect(r1GPU.rgbChangeRatio == 1.0)
        #expect(r1GPU.rgb.count == 3072)
        #expect(r1GPU.luma.count == 1024)
        #expect(r1GPU.base64RGB.count == 4096)
        if gpu.usesMetal {
            #expect(r1GPU.backend == .metal)
        }

        // Uncommitted compute must keep baseline untouched.
        let stillFirst = try #require(gpu.compute(pbA, width: width, height: height))
        #expect(stillFirst.lumaChangeRatio == 1.0)

        gpu.commit(r1GPU)
        cpu.commit(r1CPU)

        // Same frame reports zero change.
        let sameGPU = try #require(gpu.compute(pbA, width: width, height: height))
        #expect(sameGPU.lumaChangeRatio == 0.0)
        #expect(sameGPU.rgbChangeRatio == 0.0)

        // Modified region produces identical change ratios across GPU, CPU, and pure static helper.
        let r2GPU = try #require(gpu.compute(pbB, width: width, height: height))
        let r2CPU = try #require(cpu.compute(pbB, width: width, height: height))
        #expect(r2GPU.rgb == r2CPU.rgb)
        #expect(r2GPU.luma == r2CPU.luma)
        #expect(r2GPU.lumaChangeRatio == r2CPU.lumaChangeRatio)
        #expect(r2GPU.rgbChangeRatio == r2CPU.rgbChangeRatio)
        #expect(r2GPU.lumaChangeRatio > 0.05)
        #expect(r2GPU.rgbChangeRatio >= r2GPU.lumaChangeRatio)

        let staticRatios = MetalTileDiffer.diffRatios(beforeRGB: r1GPU.rgb, afterRGB: r2GPU.rgb)
        #expect(staticRatios.lumaRatio == r2GPU.lumaChangeRatio)
        #expect(staticRatios.rgbRatio == r2GPU.rgbChangeRatio)

        gpu.reset()
        let afterReset = try #require(gpu.compute(pbA, width: width, height: height))
        #expect(afterReset.lumaChangeRatio == 1.0)
    }

    @Test func equalLumaRedToGreenRegistersInRGBRatioOnly() throws {
        // Pure red (255, 0, 0) -> luma 76; green (0, 130, 0) -> luma 76.
        let pbRed = try Self.makePixelBuffer(width: 320, height: 320, ioSurface: true) { _, _ in (255, 0, 0) }
        let pbGreen = try Self.makePixelBuffer(width: 320, height: 320, ioSurface: true) { _, _ in (0, 130, 0) }
        let differ = MetalTileDiffer()
        let r1 = try #require(differ.compute(pbRed, width: 320, height: 320))
        differ.commit(r1)
        let r2 = try #require(differ.compute(pbGreen, width: 320, height: 320))
        #expect(r2.lumaChangeRatio == 0.0)
        #expect(r2.rgbChangeRatio == 1.0)
    }

    @Test func secureFieldRedactionAndPrivateMaskingNeverLeakPixelsIntoTileGrid() throws {
        let width = 320
        let height = 320
        // Frame 1: white background, red inside password rect, blue outside private window.
        let pb1 = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { x, y in
            if x >= 40 && x < 120 && y >= 40 && y < 120 { return (240, 20, 20) } // password field
            if x >= 220 && y >= 220 { return (20, 40, 240) } // outside private app window
            return (200, 200, 200)
        }
        // Frame 2: password field and outside window flip drastically; visible app area stays identical.
        let pb2 = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { x, y in
            if x >= 40 && x < 120 && y >= 40 && y < 120 { return (10, 250, 240) } // password changed
            if x >= 220 && y >= 220 { return (250, 240, 10) } // foreign window changed
            return (200, 200, 200)
        }

        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 320, heightPt: 320, scale: 1)
        let redacted = TilePixelRect.redactedRects(fields: [CGRect(x: 40, y: 40, width: 80, height: 80)],
                                                   width: width, height: height, area: area)
        let allowed = TilePixelRect.allowedRects(rects: [[0, 0, 200, 200]], width: width, height: height)

        for forceCPU in [false, true] {
            let differ = MetalTileDiffer(forceCPU: forceCPU)
            // Empty Private-mode allowed list must fail closed.
            #expect(differ.compute(pb1, width: width, height: height, redacted: [], allowed: []) == nil)

            let r1 = try #require(differ.compute(pb1, width: width, height: height, redacted: redacted, allowed: allowed))
            differ.commit(r1)
            let r2 = try #require(differ.compute(pb2, width: width, height: height, redacted: redacted, allowed: allowed))

            // Neither password edits nor out-of-window changes may shift any tile.
            #expect(r1.rgb == r2.rgb)
            #expect(r2.lumaChangeRatio == 0.0)
            #expect(r2.rgbChangeRatio == 0.0)

            // Tile deep inside password field (tile col 7, row 7 -> px 70..80) must be solid black (0,0,0).
            let pwIdx = (7 * 32 + 7) * 3
            #expect(r1.rgb[pwIdx] == 0 && r1.rgb[pwIdx + 1] == 0 && r1.rgb[pwIdx + 2] == 0)
            // Tile outside allowed private window (tile col 25, row 25 -> px 250..260) must be solid black (0,0,0).
            let outIdx = (25 * 32 + 25) * 3
            #expect(r1.rgb[outIdx] == 0 && r1.rgb[outIdx + 1] == 0 && r1.rgb[outIdx + 2] == 0)
            // Tile inside allowed visible area (tile col 15, row 15 -> px 150..160) must reflect (200,200,200).
            let visIdx = (15 * 32 + 15) * 3
            #expect(r1.rgb[visIdx] == 200 && r1.rgb[visIdx + 1] == 200 && r1.rgb[visIdx + 2] == 200)
        }
    }

    @Test func cpuTileDiffChecksTheBufferExtentBeforeReadingPixels() throws {
        let pb = try Self.makePixelBuffer(width: 97, height: 65, ioSurface: false) { _, _ in (1, 2, 3) }
        let cpu = MetalTileDiffer(forceCPU: true)
        #expect(cpu.compute(pb, width: 98, height: 65) == nil)
        #expect(cpu.compute(pb, width: 97, height: 66) == nil)
        #expect(cpu.compute(pb, width: 97, height: 65) != nil)
    }

    @Test(arguments: [19, 97], [false, true])
    func cpuTileMasksMatchPaintingHiddenPixelsBlack(width: Int, useAllowList: Bool) throws {
        // Odd dimensions and thin redactions in separate tiles, with or without an allow list.
        let height = 65
        let allowed = [
            TilePixelRect(x0: 0, y0: 0, x1: Int32(width / 2), y1: 64),
            TilePixelRect(x0: Int32(width / 3), y0: 27, x1: Int32(width), y1: 65),
        ]
        let redacted = [
            TilePixelRect(x0: 2, y0: 1, x1: 3, y1: 64),
            TilePixelRect(x0: 3, y0: 6, x1: 12, y1: 16),
            TilePixelRect(x0: Int32(width - 1), y0: 0, x1: Int32(width), y1: 65),
        ]
        func color(_ x: Int, _ y: Int) -> (UInt8, UInt8, UInt8) {
            (UInt8(x + 40), UInt8(y + 80), 180)
        }
        let original = try Self.makePixelBuffer(width: width, height: height, ioSurface: false, fill: color)
        let painted = try Self.makePixelBuffer(width: width, height: height, ioSurface: false) { x, y in
            let visible = !useAllowList || (x < width / 2 && y < 64) || (x >= width / 3 && y >= 27)
            let hidden = x == width - 1 || (x == 2 && (1..<64).contains(y))
                || ((3..<12).contains(x) && (6..<16).contains(y))
            return visible && !hidden ? color(x, y) : (0, 0, 0)
        }

        let cpu = MetalTileDiffer(forceCPU: true)
        let initial = try #require(cpu.compute(original, width: width, height: height))
        cpu.commit(initial)
        let expected = try #require(cpu.compute(painted, width: width, height: height))
        let actual = try #require(cpu.compute(original, width: width, height: height,
                                              redacted: redacted, allowed: useAllowList ? allowed : nil))
        #expect(actual == expected)
        #expect(actual.rgbChangeRatio > 0)
        #expect(cpu.compute(original, width: width, height: height, allowed: []) == nil)
        cpu.commit(actual)
        let unchanged = try #require(cpu.compute(painted, width: width, height: height))
        #expect(unchanged.lumaChangeRatio == 0)
        #expect(unchanged.rgbChangeRatio == 0)
    }

    @Test func screenCapturerEmitsValidatedTileMetaAndRespectsOptOut() throws {
        var frames: [CapturedFrame] = []
        let capturer = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { frames.append($0) }
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 320, heightPt: 200, scale: 2)
        capturer.display = area
        capturer.fullDisplay = area
        // Mask the top-left quarter as a secure field.
        capturer.secureFields = { _ in .mask([CGRect(x: 0, y: 0, width: 160, height: 100)]) }

        let pb1 = try Self.makePixelBuffer(width: 640, height: 400, ioSurface: true) { x, y in
            if x < 320 && y < 200 { return (240, 20, 20) } // inside password field
            return (180, 180, 180)
        }
        let pb2 = try Self.makePixelBuffer(width: 640, height: 400, ioSurface: true) { x, y in
            if x < 320 && y < 200 { return (20, 240, 20) } // changed ONLY inside password field
            return (180, 180, 180)
        }
        let pb3 = try Self.makePixelBuffer(width: 640, height: 400, ioSurface: true) { x, y in
            if x >= 320 && y >= 200 { return (30, 60, 220) } // changed outside password field
            return (180, 180, 180)
        }

        capturer.emit(pb1, width: 640, height: 400, changed: [0, 0, 640, 400], area: area)
        capturer.emit(pb2, width: 640, height: 400, changed: [], area: area)
        capturer.emit(pb3, width: 640, height: 400, changed: [320, 200, 320, 200], area: area)

        #expect(frames.count == 3)
        let meta1 = frames[0].meta
        let meta2 = frames[1].meta
        let meta3 = frames[2].meta

        let grid1 = try #require(meta1.tile_grid)
        let raw1 = try #require(Data(base64Encoded: grid1))
        #expect(raw1.count == 3072)
        #expect(meta1.tile_diff_ratio == 1.0)
        #expect(meta1.tile_rgb_diff_ratio == 1.0)

        // Password-only edit must report 0% tile diff and identical grid.
        #expect(meta2.tile_grid == grid1)
        #expect(meta2.tile_diff_ratio == 0.0)
        #expect(meta2.tile_rgb_diff_ratio == 0.0)

        // Visible quarter change must report ~25% tiles changed.
        let r3 = try #require(meta3.tile_diff_ratio)
        #expect(r3 >= 0.20 && r3 <= 0.30)
        #expect(meta1.diff_tiles == [])
        #expect(meta1.diff_tile_overflow == true)
        #expect(meta2.diff_tiles == [])
        #expect(meta2.diff_tile_overflow == false)
        let d3 = try #require(meta3.diff_tiles)
        #expect(d3.count == MetalTileDiffer.maxDiffTiles)
        #expect(meta3.diff_tile_overflow == true)

        // Multi-display opt-out emits no tile_grid so DisplayStream metadata stays <= 2048 bytes.
        var segmentedOpts = CaptureOptions()
        segmentedOpts.emitTileGrid = false
        var segmentedFrames: [CapturedFrame] = []
        let segmented = ScreenCapturer(options: segmentedOpts, clock: SessionClock()) { segmentedFrames.append($0) }
        segmented.display = area
        segmented.fullDisplay = area
        segmented.secureFields = { _ in .mask([]) }
        segmented.emit(pb1, width: 640, height: 400, changed: [], area: area)
        #expect(segmentedFrames.count == 1)
        #expect(segmentedFrames[0].meta.tile_grid == nil)
        #expect(segmentedFrames[0].meta.tile_diff_ratio == nil)
        #expect(segmentedFrames[0].meta.tile_rgb_diff_ratio == nil)
        #expect(segmentedFrames[0].meta.diff_tiles == nil)
        #expect(segmentedFrames[0].meta.diff_tile_overflow == nil)
    }

    @Test(arguments: [true, false])
    func fineDiffTilesCatchSmallSubTileDigitOnBothMetalAndCPU(ioSurface: Bool) throws {
        // 1088x704 has 34x22 = 748 px per 32x32 tile. A 4x5 = 20 px white stroke
        // shifts the tile mean by only ~5.7 (< 12), washing out coarse tile ratios,
        // yet lossless diff_tiles must catch it identically on Metal GPU and CPU.
        let width = 1088
        let height = 704
        let tileCol = 10
        let tileRow = 5
        let tileIdx = tileRow * 32 + tileCol
        let x0 = (tileCol * width) / 32 // 340
        let y0 = (tileRow * height) / 32 // 110

        let base = try Self.makePixelBuffer(width: width, height: height, ioSurface: ioSurface) { _, _ in (40, 40, 40) }
        let withDigit = try Self.makePixelBuffer(width: width, height: height, ioSurface: ioSurface) { x, y in
            if x >= x0 + 6 && x < x0 + 10 && y >= y0 + 4 && y < y0 + 9 {
                return (255, 255, 255)
            }
            return (40, 40, 40)
        }
        let tinyNoise = try Self.makePixelBuffer(width: width, height: height, ioSurface: ioSurface) { x, y in
            if (x == x0 + 6 || x == x0 + 7) && y == y0 + 4 {
                return (255, 255, 255) // only 2 px (< fineTileMinPixels=4)
            }
            if x >= x0 + 10 && x < x0 + 20 && y >= y0 + 10 && y < y0 + 16 {
                return (50, 50, 50) // delta 10 (< finePixelDeltaThreshold=12)
            }
            return (40, 40, 40)
        }

        let gpu = MetalTileDiffer()
        let cpu = MetalTileDiffer(forceCPU: true)
        let r0GPU = try #require(gpu.compute(base, width: width, height: height))
        let r0CPU = try #require(cpu.compute(base, width: width, height: height))
        #expect(r0GPU.diffTiles.isEmpty && r0GPU.diffTileOverflow == true)
        #expect(r0CPU.diffTiles.isEmpty && r0CPU.diffTileOverflow == true)
        gpu.commit(r0GPU)
        cpu.commit(r0CPU)

        // Sub-threshold noise must produce zero diff_tiles and nil changedRect.
        let noiseGPU = try #require(gpu.compute(tinyNoise, width: width, height: height))
        let noiseCPU = try #require(cpu.compute(tinyNoise, width: width, height: height))
        #expect(noiseGPU.diffTiles.isEmpty && noiseGPU.diffTileOverflow == false && noiseGPU.changedRect == nil)
        #expect(noiseCPU.diffTiles.isEmpty && noiseCPU.diffTileOverflow == false && noiseCPU.changedRect == nil)

        // 4x5 digit stroke washes out coarse ratio (0.0) but emits exact [tileIdx, 20, 215, 4, 5].
        let digitGPU = try #require(gpu.compute(withDigit, width: width, height: height))
        let digitCPU = try #require(cpu.compute(withDigit, width: width, height: height))
        #expect(digitGPU.lumaChangeRatio == 0.0 && digitGPU.rgbChangeRatio == 0.0)
        #expect(digitCPU.lumaChangeRatio == 0.0 && digitCPU.rgbChangeRatio == 0.0)
        #expect(digitGPU.diffTiles == [[tileIdx, 20, 215, 4, 5]])
        #expect(digitCPU.diffTiles == [[tileIdx, 20, 215, 4, 5]])
        #expect(digitGPU.diffTileOverflow == false && digitCPU.diffTileOverflow == false)
        #expect(digitGPU.changedRect == [x0, y0, 34, 22])
        #expect(digitCPU.changedRect == [x0, y0, 34, 22])
    }

    @Test func diffTilesRespectPrivacyMasksAndDeterministicOverflowSorting() throws {
        let width = 640
        let height = 320 // 20x10 px per tile
        let base = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { _, _ in (60, 60, 60) }
        // Mutate 40 tiles with distinct pixel counts to verify deterministic sorting and 32-entry cap.
        let manyChanged = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { x, y in
            let gx = (x * 32) / width
            let gy = (y * 32) / height
            let idx = gy * 32 + gx
            if idx < 40 {
                let lx = x - (gx * width) / 32
                let ly = y - (gy * height) / 32
                // Higher idx gets more changed pixels so descending sort puts idx 39 first.
                let pxCount = 5 + idx
                if ly * 20 + lx < pxCount {
                    return (220, 60, 60)
                }
            }
            return (60, 60, 60)
        }
        // Mutate only inside redacted tile 0 (0..20, 0..10).
        let redactedOnly = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { x, y in
            if x >= 2 && x < 12 && y >= 2 && y < 8 { return (240, 20, 20) }
            return (60, 60, 60)
        }

        let redactRect = [TilePixelRect(x0: 0, y0: 0, x1: 20, y1: 10)]
        for forceCPU in [false, true] {
            let maskedDiffer = MetalTileDiffer(forceCPU: forceCPU)
            let bMask = try #require(maskedDiffer.compute(base, width: width, height: height, redacted: redactRect))
            maskedDiffer.commit(bMask)

            let rMask = try #require(maskedDiffer.compute(redactedOnly, width: width, height: height, redacted: redactRect))
            #expect(rMask.diffTiles.isEmpty)
            #expect(rMask.diffTileOverflow == false)
            #expect(rMask.changedRect == nil)

            let manyDiffer = MetalTileDiffer(forceCPU: forceCPU)
            let bMany = try #require(manyDiffer.compute(base, width: width, height: height))
            manyDiffer.commit(bMany)

            let rMany = try #require(manyDiffer.compute(manyChanged, width: width, height: height))
            #expect(rMany.diffTiles.count == MetalTileDiffer.maxDiffTiles)
            #expect(rMany.diffTileOverflow == true)
            #expect(rMany.diffTiles.first?[0] == 39)
            #expect(rMany.diffTiles.last?[0] == 8)
            for i in 1..<rMany.diffTiles.count {
                #expect(rMany.diffTiles[i - 1][1] >= rMany.diffTiles[i][1])
            }
        }
    }

    @Test func screenCapturerProcessUsesLosslessTileDiffWhenFrameGateMissesSmallStroke() throws {
        // 1088x704: FrameGate samples 256x160 cell centers. Find a 3x3 patch that sits strictly
        // between FrameGate sample points so FrameGate.diff returns nil, while MetalTileDiffer catches it.
        let width = 1088
        let height = 704
        let sampledXs = Set((0..<FrameGate.cols).map { min(width - 1, ($0 * width + width / 2) / FrameGate.cols) })
        let sampledYs = Set((0..<FrameGate.rows).map { min(height - 1, ($0 * height + height / 2) / FrameGate.rows) })
        let foundX: Int? = (200..<(width - 20)).first { x in
            guard !sampledXs.contains(x), !sampledXs.contains(x + 1), !sampledXs.contains(x + 2) else { return false }
            return (x * 32) / width == ((x + 2) * 32) / width
        }
        let foundY: Int? = (200..<(height - 20)).first { y in
            guard !sampledYs.contains(y), !sampledYs.contains(y + 1), !sampledYs.contains(y + 2) else { return false }
            return (y * 32) / height == ((y + 2) * 32) / height
        }
        let gapX = try #require(foundX)
        let gapY = try #require(foundY)

        let pb1 = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { _, _ in (35, 35, 35) }
        let pb2 = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { x, y in
            if x >= gapX && x < gapX + 3 && y >= gapY && y < gapY + 3 {
                return (255, 255, 255) // 9 px bright stroke strictly off FrameGate sample grid
            }
            return (35, 35, 35)
        }

        var frames: [CapturedFrame] = []
        let capturer = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { frames.append($0) }
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1088, heightPt: 704, scale: 1)
        capturer.display = area
        capturer.fullDisplay = area
        capturer.secureFields = { _ in .mask([]) }
        var fakeTime = 1.0
        capturer.now = { fakeTime }

        capturer.queue.sync {
            capturer.process(pb1, status: .complete, displayTime: nil, captured: 1.0)
            fakeTime = 1.1 // well under 1.0s heartbeat so frame 2 only emits if detected as changed
            capturer.process(pb2, status: .complete, displayTime: nil, captured: 1.1)
        }

        #expect(frames.count == 2)
        let second = try #require(frames.last)
        let rect = try #require(second.changedRect)
        #expect(!rect.isEmpty)
        let tiles = try #require(second.meta.diff_tiles)
        #expect(tiles.count == 1)
        #expect(tiles[0][1] == 9)
        #expect(second.meta.diff_tile_overflow == false)
    }

    @Test func uncommittedCrossSizeComputeNeverReadsUninitializedMetalBaseline() throws {
        // Reproduces P0 review scenario: commit (640x400), run uncommitted compute at (512x320),
        // run uncommitted compute back at (640x400), then compute unchanged (640x400) again.
        // prevMaskedTex must stay intact across uncommitted calls and never emit bogus diffs.
        let differ = MetalTileDiffer()
        let pbA = try Self.makePixelBuffer(width: 640, height: 400, ioSurface: true) { _, _ in (70, 80, 90) }
        let pbB = try Self.makePixelBuffer(width: 512, height: 320, ioSurface: true) { _, _ in (200, 30, 30) }

        let r1 = try #require(differ.compute(pbA, width: 640, height: 400))
        differ.commit(r1)

        // Uncommitted cross-size compute must NOT destroy committed 640x400 prevMaskedTex.
        _ = try #require(differ.compute(pbB, width: 512, height: 320))
        let r3 = try #require(differ.compute(pbA, width: 640, height: 400))
        #expect(r3.diffTiles.isEmpty)
        #expect(r3.diffTileOverflow == false)
        #expect(r3.changedRect == nil)

        let r4 = try #require(differ.compute(pbA, width: 640, height: 400))
        #expect(r4.diffTiles.isEmpty)
        #expect(r4.diffTileOverflow == false)
        #expect(r4.changedRect == nil)
    }

    @Test(arguments: [true, false])
    func maskedPixelTransitionEmitsDiffTilesSymmetricallyWithoutViolatingProtocolInvariant(forceCPU: Bool) throws {
        // Reproduces P1 review scenario: unmasked bright tile 0 transitions to password-redacted (0,0,0).
        // Must NOT emit changedRect != nil with diffTiles == [] and diffTileOverflow == false.
        let width = 640, height = 320 // 20x10 px per tile
        let pb = try Self.makePixelBuffer(width: width, height: height, ioSurface: !forceCPU) { _, _ in (220, 220, 220) }
        let differ = MetalTileDiffer(forceCPU: forceCPU)
        let r0 = try #require(differ.compute(pb, width: width, height: height))
        differ.commit(r0)

        let maskTile0 = [TilePixelRect(x0: 0, y0: 0, x1: 20, y1: 10)]
        let masked = try #require(differ.compute(pb, width: width, height: height, redacted: maskTile0))
        #expect(masked.changedRect != nil)
        #expect(masked.diffTiles.count == 1)
        #expect(masked.diffTiles[0][0] == 0)
        #expect(masked.diffTiles[0][1] == 200)
        #expect(masked.diffTileOverflow == false)

        // Symmetry: removing the mask also emits exact tile 0 diff_tiles.
        differ.commit(masked)
        let unmasked = try #require(differ.compute(pb, width: width, height: height))
        #expect(unmasked.changedRect != nil)
        #expect(unmasked.diffTiles.count == 1)
        #expect(unmasked.diffTiles[0][0] == 0)
        #expect(unmasked.diffTiles[0][1] == 200)
        #expect(unmasked.diffTileOverflow == false)
    }
}
