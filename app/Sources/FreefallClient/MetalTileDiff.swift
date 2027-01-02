import CoreGraphics
import CoreVideo
import Foundation
import FreefallCore
import Metal

/// Half-open pixel rectangle `[x0, x1) x [y0, y1)` in top-left frame pixel space.
public struct TilePixelRect: Equatable, Sendable {
    public var x0: Int32
    public var y0: Int32
    public var x1: Int32
    public var y1: Int32

    public init(x0: Int32, y0: Int32, x1: Int32, y1: Int32) {
        self.x0 = x0
        self.y0 = y0
        self.x1 = x1
        self.y1 = y1
    }

    /// Match `ScreenCapturer.redacted(_:fields:width:height:area:)` pixel for pixel:
    /// Quartz global points -> frame pixels, expanded outward by 2 px and clamped.
    public static func redactedRects(fields: [CGRect], width: Int, height: Int, area: DisplayGeometry) -> [TilePixelRect] {
        guard !fields.isEmpty, width > 0, height > 0, area.widthPt > 0, area.heightPt > 0 else { return [] }
        let sx = Double(width) / area.widthPt
        let sy = Double(height) / area.heightPt
        let extent = CGRect(x: 0, y: 0, width: width, height: height)
        var out: [TilePixelRect] = []
        out.reserveCapacity(fields.count)
        for f in fields where [f.origin.x, f.origin.y, f.size.width, f.size.height].allSatisfy(\.isFinite)
            && f.size.width > 0 && f.size.height > 0 {
            let top = (Double(f.minY) - area.y) * sy
            // Mirror CoreImage's bottom-left integral rounding, then flip back to top-left origin.
            let ciRect = CGRect(
                x: (Double(f.minX) - area.x) * sx,
                y: Double(height) - top - Double(f.height) * sy,
                width: Double(f.width) * sx,
                height: Double(f.height) * sy
            )
            let r = ciRect.insetBy(dx: -2, dy: -2).integral.intersection(extent)
            guard !r.isNull && !r.isEmpty else { continue }
            let x0 = Int32(max(0, min(width, Int(r.minX))))
            let x1 = Int32(max(0, min(width, Int(r.maxX))))
            let y0 = Int32(max(0, min(height, height - Int(r.maxY))))
            let y1 = Int32(max(0, min(height, height - Int(r.minY))))
            if x1 > x0 && y1 > y0 {
                out.append(TilePixelRect(x0: x0, y0: y0, x1: x1, y1: y1))
            }
        }
        return out
    }

    /// Convert top-left frame pixel `[x, y, w, h]` rectangles (from `CaptureSource.maskRects`).
    public static func allowedRects(rects: [[Int]], width: Int, height: Int) -> [TilePixelRect] {
        guard width > 0, height > 0 else { return [] }
        var out: [TilePixelRect] = []
        out.reserveCapacity(rects.count)
        for r in rects where r.count == 4 {
            let x0 = Int32(max(0, min(width, r[0])))
            let y0 = Int32(max(0, min(height, r[1])))
            let x1 = Int32(max(0, min(width, r[0] + r[2])))
            let y1 = Int32(max(0, min(height, r[1] + r[3])))
            if x1 > x0 && y1 > y0 {
                out.append(TilePixelRect(x0: x0, y0: y0, x1: x1, y1: y1))
            }
        }
        return out
    }
}

/// Output of one privacy-masked 32x32 tile summary and frame diff pass.
public struct TileDiffResult: Equatable, Sendable {
    public enum Backend: String, Equatable, Sendable {
        case metal
        case cpuFallback
    }

    public let cols: Int
    public let rows: Int
    /// Tightly packed 32x32 RGB bytes (`cols * rows * 3 == 3072`).
    public let rgb: [UInt8]
    /// BT.601 luma bytes (`cols * rows == 1024`), matching Pillow `convert("L")`.
    public let luma: [UInt8]
    /// Fraction of luma tiles differing by >= `lumaThreshold` from the committed baseline.
    public let lumaChangeRatio: Double
    /// Fraction of RGB tiles with max channel delta >= `rgbThreshold` from the committed baseline.
    public let rgbChangeRatio: Double
    /// Up to `MetalTileDiffer.maxDiffTiles` sparse lossless changed 32x32 tile summaries sorted by
    /// `(changed_px DESC, max_delta DESC, tile_idx ASC)`: `[tile_idx, changed_px, max_delta, span_w, span_h]`.
    public let diffTiles: [[Int]]
    /// True when more than `MetalTileDiffer.maxDiffTiles` tiles changed (or on initial/resized frame).
    public let diffTileOverflow: Bool
    /// Tight `[x, y, w, h]` pixel bounding box of changed tiles (coarse or fine), or nil when unchanged.
    public let changedRect: [Int]?
    public let backend: Backend
    internal let commitToken: UInt64

    public var base64RGB: String { Data(rgb).base64EncodedString() }

    public static func == (lhs: TileDiffResult, rhs: TileDiffResult) -> Bool {
        lhs.cols == rhs.cols
            && lhs.rows == rhs.rows
            && lhs.rgb == rhs.rgb
            && lhs.luma == rhs.luma
            && lhs.lumaChangeRatio == rhs.lumaChangeRatio
            && lhs.rgbChangeRatio == rhs.rgbChangeRatio
            && lhs.diffTiles == rhs.diffTiles
            && lhs.diffTileOverflow == rhs.diffTileOverflow
            && lhs.changedRect == rhs.changedRect
            && lhs.backend == rhs.backend
    }
}

/// Metal-accelerated 32x32 grid downsampler and frame-diff engine for macOS capture.
///
/// Uses a 64-thread-per-tile threadgroup compute shader over zero-copy IOSurface
/// `CVMetalTextureCache` textures (with texture upload fallback for non-IOSurface
/// buffers and a bit-identical CPU fallback when no Metal device is available).
/// Applies secure-field redactions and Private-mode window masks directly inside
/// the reduction kernel so unmasked pixels never influence the emitted 32x32 grid
/// or lossless `diff_tiles` baseline.
///
/// Not thread-safe: invoke on a single serial queue (such as `ScreenCapturer.queue`).
public final class MetalTileDiffer {
    public static let cols = 32
    public static let rows = 32
    public static let tileCount = cols * rows
    public static let rgbByteCount = tileCount * 3
    public static let defaultLumaThreshold = 12
    public static let defaultRGBThreshold = 12
    /// Per-pixel channel delta counted toward fine-grained small-change detection.
    public static let finePixelDeltaThreshold = 12
    /// Minimum per-tile peak pixel delta to flag a small UI change (aligned with Windows `tile_diff.rs`).
    public static let fineTileMaxDeltaThreshold = 24
    /// Minimum changed pixels inside a tile to ignore 1-3 px subpixel noise.
    public static let fineTileMinPixels = 4
    /// Maximum sparse `diff_tiles` entries sent over the wire per frame.
    public static let maxDiffTiles = 32
    /// Protocol cap on per-tile changed bounding-box span width/height.
    public static let maxDiffTileSpan = 16_384

    /// Deterministically sort sparse `diff_tiles` by `(changed_px DESC, max_delta DESC, tile_idx ASC)`
    /// and truncate to `maxDiffTiles`, returning `true` if more than `maxDiffTiles` tiles changed.
    public static func finalizeDiffTiles(_ raw: inout [[Int]]) -> Bool {
        raw.sort { a, b in
            if a[1] != b[1] { return a[1] > b[1] }
            if a[2] != b[2] { return a[2] > b[2] }
            return a[0] < b[0]
        }
        let overflow = raw.count > maxDiffTiles
        if overflow {
            raw.removeSubrange(maxDiffTiles...)
        }
        return overflow
    }

    public let lumaThreshold: Int
    public let rgbThreshold: Int

    private struct TileParams {
        var srcWidth: UInt32
        var srcHeight: UInt32
        var gridCols: UInt32
        var gridRows: UInt32
        var redactCount: UInt32
        var allowCount: UInt32
        var hasPrevTex: UInt32
        var finePixelThreshold: UInt32
    }

    private struct TileFineOut {
        var finePixels: UInt32
        var maxDelta: UInt32
        var minX: UInt32
        var maxX: UInt32
        var minY: UInt32
        var maxY: UInt32
    }

    private final class MetalResources {
        private struct SharedPipelines: @unchecked Sendable {
            let device: MTLDevice
            let gridPipeline: MTLComputePipelineState
            let diffPipeline: MTLComputePipelineState
        }

        private static let shared: SharedPipelines? = {
            guard let device = MTLCreateSystemDefaultDevice(),
                  let library = try? device.makeLibrary(source: MetalTileDiffer.shaderSource, options: nil),
                  let gridFn = library.makeFunction(name: "tile_grid_32x32_tg"),
                  let diffFn = library.makeFunction(name: "tile_diff_32x32"),
                  let gridPipeline = try? device.makeComputePipelineState(function: gridFn),
                  let diffPipeline = try? device.makeComputePipelineState(function: diffFn)
            else {
                return nil
            }
            return SharedPipelines(device: device, gridPipeline: gridPipeline, diffPipeline: diffPipeline)
        }()

        let device: MTLDevice
        let commandQueue: MTLCommandQueue
        let gridPipeline: MTLComputePipelineState
        let diffPipeline: MTLComputePipelineState
        let textureCache: CVMetalTextureCache?
        let curRGB: MTLBuffer
        let prevRGB: MTLBuffer
        let curLuma: MTLBuffer
        let prevLuma: MTLBuffer
        let counts: MTLBuffer
        let fineOut: MTLBuffer
        let dummyRect: MTLBuffer
        let dummyPrevTex: MTLTexture
        var uploadTexture: MTLTexture?
        var prevMaskedTex: MTLTexture?
        var prevMaskedDims: (width: Int, height: Int)?
        var curMaskedTex: MTLTexture?
        var curMaskedDims: (width: Int, height: Int)?

        init?() {
            let dummyDesc = MTLTextureDescriptor.texture2DDescriptor(
                pixelFormat: .bgra8Unorm, width: 1, height: 1, mipmapped: false
            )
            dummyDesc.usage = .shaderRead
            dummyDesc.storageMode = .private
            guard let shared = Self.shared,
                  let commandQueue = shared.device.makeCommandQueue(),
                  let curRGB = shared.device.makeBuffer(length: MetalTileDiffer.rgbByteCount, options: .storageModeShared),
                  let prevRGB = shared.device.makeBuffer(length: MetalTileDiffer.rgbByteCount, options: .storageModeShared),
                  let curLuma = shared.device.makeBuffer(length: MetalTileDiffer.tileCount, options: .storageModeShared),
                  let prevLuma = shared.device.makeBuffer(length: MetalTileDiffer.tileCount, options: .storageModeShared),
                  let counts = shared.device.makeBuffer(length: MemoryLayout<UInt32>.stride * 2, options: .storageModeShared),
                  let fineOut = shared.device.makeBuffer(
                      length: MemoryLayout<TileFineOut>.stride * MetalTileDiffer.tileCount,
                      options: .storageModeShared
                  ),
                  let dummyRect = shared.device.makeBuffer(length: MemoryLayout<TilePixelRect>.stride, options: .storageModeShared),
                  let dummyPrevTex = shared.device.makeTexture(descriptor: dummyDesc)
            else {
                return nil
            }
            var cache: CVMetalTextureCache?
            _ = CVMetalTextureCacheCreate(kCFAllocatorDefault, nil, shared.device, nil, &cache)
            self.device = shared.device
            self.commandQueue = commandQueue
            self.gridPipeline = shared.gridPipeline
            self.diffPipeline = shared.diffPipeline
            self.textureCache = cache
            self.curRGB = curRGB
            self.prevRGB = prevRGB
            self.curLuma = curLuma
            self.prevLuma = prevLuma
            self.counts = counts
            self.fineOut = fineOut
            self.dummyRect = dummyRect
            self.dummyPrevTex = dummyPrevTex
        }

        /// Allocate or reuse ONLY the scratch working texture (`curMaskedTex`) without
        /// touching the committed `prevMaskedTex` baseline, so uncommitted cross-size
        /// `compute()` calls can never destroy or expose uninitialized `.private` VRAM.
        func ensureCurMaskedTexture(width: Int, height: Int) -> MTLTexture? {
            if let dims = curMaskedDims, dims.width == width, dims.height == height,
               let cur = curMaskedTex {
                return cur
            }
            let desc = MTLTextureDescriptor.texture2DDescriptor(
                pixelFormat: .bgra8Unorm, width: width, height: height, mipmapped: false
            )
            desc.usage = [.shaderRead, .shaderWrite]
            desc.storageMode = .private
            guard let cur = device.makeTexture(descriptor: desc) else { return nil }
            curMaskedTex = cur
            curMaskedDims = (width, height)
            return cur
        }

        func promoteCurToPrev() {
            swap(&prevMaskedTex, &curMaskedTex)
            swap(&prevMaskedDims, &curMaskedDims)
        }

        func clearPrevMaskedTexture() {
            prevMaskedTex = nil
            prevMaskedDims = nil
        }

        func clearMaskedTextures() {
            prevMaskedTex = nil
            prevMaskedDims = nil
            curMaskedTex = nil
            curMaskedDims = nil
        }

        func texture(for pb: CVPixelBuffer, width: Int, height: Int) -> (texture: MTLTexture, retained: CVMetalTexture?)? {
            if CVPixelBufferGetIOSurface(pb) != nil, let cache = textureCache {
                var cvTex: CVMetalTexture?
                let st = CVMetalTextureCacheCreateTextureFromImage(
                    kCFAllocatorDefault, cache, pb, nil, .bgra8Unorm, width, height, 0, &cvTex
                )
                if st == kCVReturnSuccess, let cvTex, let tex = CVMetalTextureGetTexture(cvTex) {
                    return (tex, cvTex)
                }
            }
            let tex: MTLTexture
            if let cached = uploadTexture, cached.width == width, cached.height == height {
                tex = cached
            } else {
                let desc = MTLTextureDescriptor.texture2DDescriptor(
                    pixelFormat: .bgra8Unorm, width: width, height: height, mipmapped: false
                )
                desc.usage = .shaderRead
                guard let created = device.makeTexture(descriptor: desc) else { return nil }
                uploadTexture = created
                tex = created
            }
            CVPixelBufferLockBaseAddress(pb, .readOnly)
            defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
            guard let base = CVPixelBufferGetBaseAddress(pb) else { return nil }
            tex.replace(
                region: MTLRegionMake2D(0, 0, width, height),
                mipmapLevel: 0,
                withBytes: base,
                bytesPerRow: CVPixelBufferGetBytesPerRow(pb)
            )
            return (tex, nil)
        }
    }

    private let metal: MetalResources?
    private var hasBaseline = false
    private var baselineRGB: [UInt8] = []
    private var baselineLuma: [UInt8] = []
    private var baselineDims: (width: Int, height: Int)?
    private var baselineBackend: TileDiffResult.Backend?
    private var baselineMaskedBGRA: [UInt8] = []
    private var pendingDims: (width: Int, height: Int)?
    private var pendingMaskedBGRA: [UInt8] = []
    private var pendingBackend: TileDiffResult.Backend?
    private var nextCommitToken: UInt64 = 0
    private var pendingCommitToken: UInt64 = 0

    /// True when the Metal GPU compute pipeline is active.
    public var usesMetal: Bool { metal != nil }

    public init(lumaThreshold: Int = defaultLumaThreshold, rgbThreshold: Int = defaultRGBThreshold, forceCPU: Bool = false) {
        self.lumaThreshold = max(1, lumaThreshold)
        self.rgbThreshold = max(1, rgbThreshold)
        self.metal = forceCPU ? nil : MetalResources()
    }

    /// Compute the privacy-masked 32x32 RGB/luma grid, coarse diff ratios, and lossless
    /// fine-grained `diff_tiles` against the committed baseline without advancing the baseline.
    /// Returns `nil` when geometry is invalid or Private-mode `allowed` is empty.
    public func compute(
        _ pb: CVPixelBuffer,
        width: Int,
        height: Int,
        redacted: [TilePixelRect] = [],
        allowed: [TilePixelRect]? = nil
    ) -> TileDiffResult? {
        guard width > 0, height > 0 else { return nil }
        if let allowed, allowed.isEmpty { return nil }
        if let metal, let result = computeMetal(metal, pb: pb, width: width, height: height, redacted: redacted, allowed: allowed) {
            return result
        }
        return computeCPU(pb, width: width, height: height, redacted: redacted, allowed: allowed)
    }

    /// Advance the diff baseline after the frame has been emitted.
    public func commit(_ result: TileDiffResult) {
        guard result.rgb.count == Self.rgbByteCount, result.luma.count == Self.tileCount else { return }
        baselineRGB = result.rgb
        baselineLuma = result.luma
        if let metal {
            result.rgb.withUnsafeBytes { src in
                if let ptr = src.baseAddress { memcpy(metal.prevRGB.contents(), ptr, Self.rgbByteCount) }
            }
            result.luma.withUnsafeBytes { src in
                if let ptr = src.baseAddress { memcpy(metal.prevLuma.contents(), ptr, Self.tileCount) }
            }
        }
        if result.commitToken != 0 && result.commitToken == pendingCommitToken, let dims = pendingDims {
            if pendingBackend == .metal, let metal {
                metal.promoteCurToPrev()
                baselineDims = dims
                baselineBackend = .metal
                baselineMaskedBGRA.removeAll(keepingCapacity: true)
            } else if pendingBackend == .cpuFallback {
                swap(&baselineMaskedBGRA, &pendingMaskedBGRA)
                metal?.clearPrevMaskedTexture()
                baselineDims = dims
                baselineBackend = .cpuFallback
            } else {
                metal?.clearPrevMaskedTexture()
                baselineDims = nil
                baselineBackend = nil
            }
        } else {
            metal?.clearPrevMaskedTexture()
            baselineDims = nil
            baselineBackend = nil
            baselineMaskedBGRA.removeAll(keepingCapacity: true)
        }
        pendingCommitToken = 0
        pendingDims = nil
        pendingBackend = nil
        hasBaseline = true
    }

    public func reset() {
        hasBaseline = false
        baselineRGB.removeAll(keepingCapacity: true)
        baselineLuma.removeAll(keepingCapacity: true)
        baselineDims = nil
        baselineBackend = nil
        baselineMaskedBGRA.removeAll(keepingCapacity: true)
        pendingDims = nil
        pendingMaskedBGRA.removeAll(keepingCapacity: true)
        pendingBackend = nil
        pendingCommitToken = 0
        metal?.clearMaskedTextures()
    }

    /// Pure reference comparator between two 32x32 RGB grids.
    public static func diffRatios(
        beforeRGB: [UInt8],
        afterRGB: [UInt8],
        lumaThreshold: Int = defaultLumaThreshold,
        rgbThreshold: Int = defaultRGBThreshold
    ) -> (lumaRatio: Double, rgbRatio: Double) {
        guard beforeRGB.count == rgbByteCount, afterRGB.count == rgbByteCount else { return (1.0, 1.0) }
        var lumaChanged = 0
        var rgbChanged = 0
        for i in 0..<tileCount {
            let o = i * 3
            let r1 = Int(beforeRGB[o]), g1 = Int(beforeRGB[o + 1]), b1 = Int(beforeRGB[o + 2])
            let r2 = Int(afterRGB[o]), g2 = Int(afterRGB[o + 1]), b2 = Int(afterRGB[o + 2])
            let l1 = (r1 * 299 + g1 * 587 + b1 * 114 + 500) / 1000
            let l2 = (r2 * 299 + g2 * 587 + b2 * 114 + 500) / 1000
            if abs(l1 - l2) >= lumaThreshold { lumaChanged += 1 }
            let dr = abs(r1 - r2), dg = abs(g1 - g2), db = abs(b1 - b2)
            if max(dr, max(dg, db)) >= rgbThreshold { rgbChanged += 1 }
        }
        return (Double(lumaChanged) / Double(tileCount), Double(rgbChanged) / Double(tileCount))
    }

    private func computeMetal(
        _ m: MetalResources,
        pb: CVPixelBuffer,
        width: Int,
        height: Int,
        redacted: [TilePixelRect],
        allowed: [TilePixelRect]?
    ) -> TileDiffResult? {
        guard let bound = m.texture(for: pb, width: width, height: height),
              let curTex = m.ensureCurMaskedTexture(width: width, height: height),
              let cb = m.commandQueue.makeCommandBuffer(),
              let enc = cb.makeComputeCommandEncoder()
        else { return nil }
        // Keep `bound.retained` alive until GPU work completes.
        let retainedTex = bound.retained

        let countsPtr = m.counts.contents().assumingMemoryBound(to: UInt32.self)
        countsPtr[0] = 0
        countsPtr[1] = 0

        let hasPixelBaseline = hasBaseline
            && baselineBackend == .metal
            && m.prevMaskedTex != nil
            && m.prevMaskedDims?.width == width
            && m.prevMaskedDims?.height == height
            && baselineDims?.width == width
            && baselineDims?.height == height
        let prevTex = hasPixelBaseline ? (m.prevMaskedTex ?? m.dummyPrevTex) : m.dummyPrevTex

        let allowList = allowed ?? []
        var params = TileParams(
            srcWidth: UInt32(width),
            srcHeight: UInt32(height),
            gridCols: UInt32(Self.cols),
            gridRows: UInt32(Self.rows),
            redactCount: UInt32(redacted.count),
            allowCount: UInt32(allowList.count),
            hasPrevTex: hasPixelBaseline ? 1 : 0,
            finePixelThreshold: UInt32(Self.finePixelDeltaThreshold)
        )

        enc.setComputePipelineState(m.gridPipeline)
        enc.setTexture(bound.texture, index: 0)
        enc.setTexture(prevTex, index: 1)
        enc.setTexture(curTex, index: 2)
        enc.setBuffer(m.curRGB, offset: 0, index: 0)
        enc.setBuffer(m.curLuma, offset: 0, index: 1)
        enc.setBytes(&params, length: MemoryLayout<TileParams>.stride, index: 2)
        if redacted.isEmpty {
            enc.setBuffer(m.dummyRect, offset: 0, index: 3)
        } else {
            let len = MemoryLayout<TilePixelRect>.stride * redacted.count
            if len <= 4096 {
                redacted.withUnsafeBytes { enc.setBytes($0.baseAddress!, length: len, index: 3) }
            } else if let buf = m.device.makeBuffer(bytes: redacted, length: len, options: .storageModeShared) {
                enc.setBuffer(buf, offset: 0, index: 3)
            } else {
                enc.endEncoding()
                return nil
            }
        }
        if allowList.isEmpty {
            enc.setBuffer(m.dummyRect, offset: 0, index: 4)
        } else {
            let len = MemoryLayout<TilePixelRect>.stride * allowList.count
            if len <= 4096 {
                allowList.withUnsafeBytes { enc.setBytes($0.baseAddress!, length: len, index: 4) }
            } else if let buf = m.device.makeBuffer(bytes: allowList, length: len, options: .storageModeShared) {
                enc.setBuffer(buf, offset: 0, index: 4)
            } else {
                enc.endEncoding()
                return nil
            }
        }
        enc.setBuffer(m.fineOut, offset: 0, index: 5)
        enc.dispatchThreadgroups(
            MTLSize(width: Self.cols, height: Self.rows, depth: 1),
            threadsPerThreadgroup: MTLSize(width: 8, height: 8, depth: 1)
        )

        if hasBaseline {
            enc.memoryBarrier(scope: .buffers)
            enc.setComputePipelineState(m.diffPipeline)
            enc.setBuffer(m.curRGB, offset: 0, index: 0)
            enc.setBuffer(m.prevRGB, offset: 0, index: 1)
            enc.setBuffer(m.curLuma, offset: 0, index: 2)
            enc.setBuffer(m.prevLuma, offset: 0, index: 3)
            enc.setBuffer(m.counts, offset: 0, index: 4)
            var thresholds = SIMD2<UInt32>(UInt32(lumaThreshold), UInt32(rgbThreshold))
            enc.setBytes(&thresholds, length: MemoryLayout<SIMD2<UInt32>>.stride, index: 5)
            enc.dispatchThreads(
                MTLSize(width: Self.tileCount, height: 1, depth: 1),
                threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1)
            )
        }
        enc.endEncoding()
        cb.commit()
        cb.waitUntilCompleted()
        _ = retainedTex
        if cb.status != .completed { return nil }

        let rgb = Array(UnsafeBufferPointer(start: m.curRGB.contents().assumingMemoryBound(to: UInt8.self), count: Self.rgbByteCount))
        let luma = Array(UnsafeBufferPointer(start: m.curLuma.contents().assumingMemoryBound(to: UInt8.self), count: Self.tileCount))
        let lumaRatio = hasBaseline ? Double(countsPtr[0]) / Double(Self.tileCount) : 1.0
        let rgbRatio = hasBaseline ? Double(countsPtr[1]) / Double(Self.tileCount) : 1.0

        nextCommitToken &+= 1
        let token = nextCommitToken
        pendingCommitToken = token
        pendingDims = (width, height)
        pendingBackend = .metal

        if !hasBaseline {
            return TileDiffResult(
                cols: Self.cols,
                rows: Self.rows,
                rgb: rgb,
                luma: luma,
                lumaChangeRatio: lumaRatio,
                rgbChangeRatio: rgbRatio,
                diffTiles: [],
                diffTileOverflow: true,
                changedRect: [0, 0, width, height],
                backend: .metal,
                commitToken: token
            )
        }

        let finePtr = m.fineOut.contents().assumingMemoryBound(to: TileFineOut.self)
        var rawDiffTiles: [[Int]] = []
        var missingFineOnChangedTile = false
        var minGx = Int.max, minGy = Int.max, maxGx = -1, maxGy = -1

        for gy in 0..<Self.rows {
            for gx in 0..<Self.cols {
                let idx = gy * Self.cols + gx
                let o = idx * 3
                let lDiff = abs(Int(luma[idx]) - Int(baselineLuma[idx])) >= lumaThreshold
                let dr = abs(Int(rgb[o + 0]) - Int(baselineRGB[o + 0]))
                let dg = abs(Int(rgb[o + 1]) - Int(baselineRGB[o + 1]))
                let db = abs(Int(rgb[o + 2]) - Int(baselineRGB[o + 2]))
                let cDiff = max(dr, max(dg, db)) >= rgbThreshold
                var fineDiff = false
                let fine = finePtr[idx]
                if hasPixelBaseline {
                    fineDiff = Int(fine.maxDelta) >= Self.fineTileMaxDeltaThreshold
                        && Int(fine.finePixels) >= Self.fineTileMinPixels
                }
                if lDiff || cDiff || fineDiff {
                    minGx = min(minGx, gx)
                    minGy = min(minGy, gy)
                    maxGx = max(maxGx, gx)
                    maxGy = max(maxGy, gy)
                    if hasPixelBaseline && fine.finePixels > 0 && fine.maxX >= fine.minX && fine.maxY >= fine.minY {
                        let spanW = min(Self.maxDiffTileSpan, max(1, Int(fine.maxX - fine.minX) + 1))
                        let spanH = min(Self.maxDiffTileSpan, max(1, Int(fine.maxY - fine.minY) + 1))
                        rawDiffTiles.append([idx, Int(fine.finePixels), Int(fine.maxDelta), spanW, spanH])
                    } else if lDiff || cDiff {
                        missingFineOnChangedTile = true
                    }
                }
            }
        }

        let overflow = hasPixelBaseline ? (Self.finalizeDiffTiles(&rawDiffTiles) || missingFineOnChangedTile) : true
        let changedRect: [Int]?
        if maxGx >= 0 {
            let rx0 = (minGx * width) / Self.cols
            let ry0 = (minGy * height) / Self.rows
            let rx1 = min(width, ((maxGx + 1) * width) / Self.cols)
            let ry1 = min(height, ((maxGy + 1) * height) / Self.rows)
            changedRect = [rx0, ry0, max(1, rx1 - rx0), max(1, ry1 - ry0)]
        } else {
            changedRect = nil
        }

        return TileDiffResult(
            cols: Self.cols,
            rows: Self.rows,
            rgb: rgb,
            luma: luma,
            lumaChangeRatio: lumaRatio,
            rgbChangeRatio: rgbRatio,
            diffTiles: hasPixelBaseline ? rawDiffTiles : [],
            diffTileOverflow: overflow,
            changedRect: changedRect,
            backend: .metal,
            commitToken: token
        )
    }

    private func computeCPU(
        _ pb: CVPixelBuffer,
        width: Int,
        height: Int,
        redacted: [TilePixelRect],
        allowed: [TilePixelRect]?
    ) -> TileDiffResult? {
        // Each unaligned read below consumes one complete BGRA pixel.
        guard CVPixelBufferGetPixelFormatType(pb) == kCVPixelFormatType_32BGRA,
              width <= CVPixelBufferGetWidth(pb), height <= CVPixelBufferGetHeight(pb),
              CVPixelBufferLockBaseAddress(pb, .readOnly) == kCVReturnSuccess else { return nil }
        defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
        guard let rawBase = CVPixelBufferGetBaseAddress(pb) else { return nil }
        let base = rawBase.assumingMemoryBound(to: UInt8.self)
        let bpr = CVPixelBufferGetBytesPerRow(pb)
        let allowList = allowed ?? []
        let hasMask = !redacted.isEmpty || !allowList.isEmpty

        let byteCount = width * height * 4
        if pendingMaskedBGRA.count != byteCount {
            pendingMaskedBGRA = [UInt8](repeating: 0, count: byteCount)
        }
        let hasPixelBaseline = hasBaseline
            && baselineBackend == .cpuFallback
            && baselineDims?.width == width
            && baselineDims?.height == height
            && baselineMaskedBGRA.count == byteCount

        var rgb = [UInt8](repeating: 0, count: Self.rgbByteCount)
        var luma = [UInt8](repeating: 0, count: Self.tileCount)
        var lumaChanged = 0
        var rgbChanged = 0
        var rawDiffTiles: [[Int]] = []
        var missingFineOnChangedTile = false
        var minGx = Int.max, minGy = Int.max, maxGx = -1, maxGy = -1

        var tileRedactions: [TilePixelRect] = []
        pendingMaskedBGRA.withUnsafeMutableBufferPointer { curOut in
            let dst = curOut.baseAddress!
            baselineMaskedBGRA.withUnsafeBufferPointer { prevIn in
                let prevPtr = hasPixelBaseline ? prevIn.baseAddress : nil
                for gy in 0..<Self.rows {
                    let y0 = (gy * height) / Self.rows
                    let y1 = max(y0 + 1, ((gy + 1) * height) / Self.rows)
                    for gx in 0..<Self.cols {
                        let x0 = (gx * width) / Self.cols
                        let x1 = max(x0 + 1, ((gx + 1) * width) / Self.cols)
                        let mask = hasMask
                            ? Self.maskForTile(x0: x0, y0: y0, x1: x1, y1: y1, redacted: redacted,
                                               allowed: allowList, matching: &tileRedactions)
                            : .visible
                        var sr = 0, sg = 0, sb = 0
                        var finePixels = 0
                        var peakDelta = 0
                        var minX = Int.max, maxX = -1, minY = Int.max, maxY = -1
                        for py in y0..<y1 {
                            let row = base + py * bpr
                            let outRow = py * width * 4
                            let py32 = Int32(py)
                            for px in x0..<x1 {
                                let dstOff = outRow + px * 4
                                var pixel = SIMD4<UInt8>.zero
                                if mask == .visible || (mask == .partial && !Self.isMasked(
                                    x: Int32(px), y: py32, redacted: tileRedactions, allowed: allowList
                                )) {
                                    pixel = UnsafeRawPointer(row).loadUnaligned(fromByteOffset: px * 4, as: SIMD4<UInt8>.self)
                                    pixel.w = 255
                                    sb &+= Int(pixel.x)
                                    sg &+= Int(pixel.y)
                                    sr &+= Int(pixel.z)
                                }
                                UnsafeMutableRawPointer(dst).storeBytes(of: pixel, toByteOffset: dstOff, as: SIMD4<UInt8>.self)
                                if let prev = prevPtr {
                                    let prior = UnsafeRawPointer(prev).loadUnaligned(fromByteOffset: dstOff, as: SIMD4<UInt8>.self)
                                    let delta = pointwiseMax(pixel, prior) &- pointwiseMin(pixel, prior)
                                    let d = Int(max(delta.x, max(delta.y, delta.z)))
                                    if d > peakDelta { peakDelta = d }
                                    if d >= Self.finePixelDeltaThreshold {
                                        finePixels &+= 1
                                        if px < minX { minX = px }
                                        if px > maxX { maxX = px }
                                        if py < minY { minY = py }
                                        if py > maxY { maxY = py }
                                    }
                                }
                            }
                        }
                        let count = (x1 - x0) * (y1 - y0)
                        let r = UInt8(min(255, max(0, Int((Double(sr) / Double(count)) + 0.5))))
                        let g = UInt8(min(255, max(0, Int((Double(sg) / Double(count)) + 0.5))))
                        let b = UInt8(min(255, max(0, Int((Double(sb) / Double(count)) + 0.5))))
                        let lNum = Int(r) * 299 + Int(g) * 587 + Int(b) * 114 + 500
                        let l = UInt8(lNum / 1000)

                        let idx = gy * Self.cols + gx
                        let o = idx * 3
                        luma[idx] = l
                        rgb[o + 0] = r
                        rgb[o + 1] = g
                        rgb[o + 2] = b
                        if hasBaseline {
                            let lDiff = abs(Int(l) - Int(baselineLuma[idx])) >= lumaThreshold
                            let dr = abs(Int(r) - Int(baselineRGB[o + 0]))
                            let dg = abs(Int(g) - Int(baselineRGB[o + 1]))
                            let db = abs(Int(b) - Int(baselineRGB[o + 2]))
                            let cDiff = max(dr, max(dg, db)) >= rgbThreshold
                            let fineDiff = hasPixelBaseline
                                && peakDelta >= Self.fineTileMaxDeltaThreshold
                                && finePixels >= Self.fineTileMinPixels
                            if lDiff { lumaChanged += 1 }
                            if cDiff { rgbChanged += 1 }
                            if lDiff || cDiff || fineDiff {
                                minGx = min(minGx, gx)
                                minGy = min(minGy, gy)
                                maxGx = max(maxGx, gx)
                                maxGy = max(maxGy, gy)
                                if hasPixelBaseline && finePixels > 0 && maxX >= minX && maxY >= minY {
                                    let spanW = min(Self.maxDiffTileSpan, max(1, maxX - minX + 1))
                                    let spanH = min(Self.maxDiffTileSpan, max(1, maxY - minY + 1))
                                    rawDiffTiles.append([idx, finePixels, peakDelta, spanW, spanH])
                                } else if lDiff || cDiff {
                                    missingFineOnChangedTile = true
                                }
                            }
                        }
                    }
                }
            }
        }

        let lumaRatio = hasBaseline ? Double(lumaChanged) / Double(Self.tileCount) : 1.0
        let rgbRatio = hasBaseline ? Double(rgbChanged) / Double(Self.tileCount) : 1.0
        nextCommitToken &+= 1
        let token = nextCommitToken
        pendingCommitToken = token
        pendingDims = (width, height)
        pendingBackend = .cpuFallback

        if !hasBaseline {
            return TileDiffResult(
                cols: Self.cols,
                rows: Self.rows,
                rgb: rgb,
                luma: luma,
                lumaChangeRatio: lumaRatio,
                rgbChangeRatio: rgbRatio,
                diffTiles: [],
                diffTileOverflow: true,
                changedRect: [0, 0, width, height],
                backend: .cpuFallback,
                commitToken: token
            )
        }

        let overflow = hasPixelBaseline ? (Self.finalizeDiffTiles(&rawDiffTiles) || missingFineOnChangedTile) : true
        let changedRect: [Int]?
        if maxGx >= 0 {
            let rx0 = (minGx * width) / Self.cols
            let ry0 = (minGy * height) / Self.rows
            let rx1 = min(width, ((maxGx + 1) * width) / Self.cols)
            let ry1 = min(height, ((maxGy + 1) * height) / Self.rows)
            changedRect = [rx0, ry0, max(1, rx1 - rx0), max(1, ry1 - ry0)]
        } else {
            changedRect = nil
        }

        return TileDiffResult(
            cols: Self.cols,
            rows: Self.rows,
            rgb: rgb,
            luma: luma,
            lumaChangeRatio: lumaRatio,
            rgbChangeRatio: rgbRatio,
            diffTiles: hasPixelBaseline ? rawDiffTiles : [],
            diffTileOverflow: overflow,
            changedRect: changedRect,
            backend: .cpuFallback,
            commitToken: token
        )
    }

    private enum TileMask { case visible, hidden, partial }

    // A tile is visible only if a single allowed rectangle covers all of it
    // (or there is no window mask) and no redaction touches any of its pixels.
    // For partial tiles, only rectangles intersecting this tile can mask a pixel in it.
    // Keep the per-pixel test for every ambiguous edge or overlap.
    private static func maskForTile(x0: Int, y0: Int, x1: Int, y1: Int,
                                    redacted: [TilePixelRect], allowed: [TilePixelRect],
                                    matching: inout [TilePixelRect]) -> TileMask {
        func covers(_ rect: TilePixelRect) -> Bool {
            Int(rect.x0) <= x0 && Int(rect.x1) >= x1 && Int(rect.y0) <= y0 && Int(rect.y1) >= y1
        }
        func intersects(_ rect: TilePixelRect) -> Bool {
            Int(rect.x0) < x1 && Int(rect.x1) > x0 && Int(rect.y0) < y1 && Int(rect.y1) > y0
        }
        matching.removeAll(keepingCapacity: true)
        for rect in redacted where intersects(rect) {
            if covers(rect) { return .hidden }
            matching.append(rect)
        }
        if !allowed.isEmpty && !allowed.contains(where: covers) {
            return allowed.contains(where: intersects) ? .partial : .hidden
        }
        return matching.isEmpty ? .visible : .partial
    }

    private static func isMasked(x: Int32, y: Int32, redacted: [TilePixelRect], allowed: [TilePixelRect]) -> Bool {
        if !allowed.isEmpty {
            var inside = false
            for r in allowed {
                if x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1 {
                    inside = true
                    break
                }
            }
            if !inside { return true }
        }
        for r in redacted {
            if x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1 {
                return true
            }
        }
        return false
    }

    private static let shaderSource = """
    #include <metal_stdlib>
    using namespace metal;

    struct RectPx {
        int x0;
        int y0;
        int x1;
        int y1;
    };

    struct TileParams {
        uint srcWidth;
        uint srcHeight;
        uint gridCols;
        uint gridRows;
        uint redactCount;
        uint allowCount;
        uint hasPrevTex;
        uint finePixelThreshold;
    };

    struct TileFineOut {
        uint finePixels;
        uint maxDelta;
        uint minX;
        uint maxX;
        uint minY;
        uint maxY;
    };

    inline bool isMasked(int x, int y, constant RectPx* redacts, uint redactCount, constant RectPx* allows, uint allowCount) {
        if (allowCount > 0u) {
            bool inside = false;
            for (uint i = 0u; i < allowCount; ++i) {
                RectPx r = allows[i];
                if (x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1) {
                    inside = true;
                    break;
                }
            }
            if (!inside) return true;
        }
        for (uint i = 0u; i < redactCount; ++i) {
            RectPx r = redacts[i];
            if (x >= r.x0 && x < r.x1 && y >= r.y0 && y < r.y1) {
                return true;
            }
        }
        return false;
    }

    // 8x8 = 64 threads cooperate per tile for exact full-pixel box average,
    // privacy-masked baseline capture, and lossless per-tile pixel diff stats.
    kernel void tile_grid_32x32_tg(
        texture2d<float, access::read> srcTex [[texture(0)]],
        texture2d<float, access::read> prevTex [[texture(1)]],
        texture2d<float, access::write> curMaskedTex [[texture(2)]],
        device uchar* outRGB [[buffer(0)]],
        device uchar* outLuma [[buffer(1)]],
        constant TileParams& p [[buffer(2)]],
        constant RectPx* redacts [[buffer(3)]],
        constant RectPx* allows [[buffer(4)]],
        device TileFineOut* fineOut [[buffer(5)]],
        uint2 tgid [[threadgroup_position_in_grid]],
        uint2 lid [[thread_position_in_threadgroup]],
        uint lidx [[thread_index_in_threadgroup]]
    ) {
        if (tgid.x >= p.gridCols || tgid.y >= p.gridRows) return;
        uint x0 = (tgid.x * p.srcWidth) / p.gridCols;
        uint x1 = max(x0 + 1u, ((tgid.x + 1u) * p.srcWidth) / p.gridCols);
        uint y0 = (tgid.y * p.srcHeight) / p.gridRows;
        uint y1 = max(y0 + 1u, ((tgid.y + 1u) * p.srcHeight) / p.gridRows);

        bool hasMask = (p.redactCount > 0u || p.allowCount > 0u);
        uint3 localSum = uint3(0u);
        uint localFinePx = 0u;
        uint localMaxDelta = 0u;
        uint localMinX = 0xFFFFFFFFu;
        uint localMaxX = 0u;
        uint localMinY = 0xFFFFFFFFu;
        uint localMaxY = 0u;

        for (uint py = y0 + lid.y; py < y1; py += 8u) {
            for (uint px = x0 + lid.x; px < x1; px += 8u) {
                int cr = 0;
                int cg = 0;
                int cb = 0;
                if (hasMask && isMasked(int(px), int(py), redacts, p.redactCount, allows, p.allowCount)) {
                    curMaskedTex.write(float4(0.0f), uint2(px, py));
                } else {
                    float4 c = srcTex.read(uint2(px, py));
                    curMaskedTex.write(c, uint2(px, py));
                    cr = int(c.r * 255.0f + 0.5f);
                    cg = int(c.g * 255.0f + 0.5f);
                    cb = int(c.b * 255.0f + 0.5f);
                    localSum += uint3(uint(cr), uint(cg), uint(cb));
                }
                if (p.hasPrevTex != 0u) {
                    float4 prev = prevTex.read(uint2(px, py));
                    int pr = int(prev.r * 255.0f + 0.5f);
                    int pg = int(prev.g * 255.0f + 0.5f);
                    int pb = int(prev.b * 255.0f + 0.5f);
                    uint d = uint(max(abs(cr - pr), max(abs(cg - pg), abs(cb - pb))));
                    if (d > localMaxDelta) { localMaxDelta = d; }
                    if (d >= p.finePixelThreshold) {
                        localFinePx += 1u;
                        localMinX = min(localMinX, px);
                        localMaxX = max(localMaxX, px);
                        localMinY = min(localMinY, py);
                        localMaxY = max(localMaxY, py);
                    }
                }
            }
        }

        threadgroup uint3 sharedSum[64];
        threadgroup uint sharedFinePx[64];
        threadgroup uint sharedMaxDelta[64];
        threadgroup uint sharedMinX[64];
        threadgroup uint sharedMaxX[64];
        threadgroup uint sharedMinY[64];
        threadgroup uint sharedMaxY[64];

        sharedSum[lidx] = localSum;
        sharedFinePx[lidx] = localFinePx;
        sharedMaxDelta[lidx] = localMaxDelta;
        sharedMinX[lidx] = localMinX;
        sharedMaxX[lidx] = localMaxX;
        sharedMinY[lidx] = localMinY;
        sharedMaxY[lidx] = localMaxY;
        threadgroup_barrier(mem_flags::mem_threadgroup);

        for (uint stride = 32u; stride > 0u; stride >>= 1u) {
            if (lidx < stride) {
                sharedSum[lidx] += sharedSum[lidx + stride];
                sharedFinePx[lidx] += sharedFinePx[lidx + stride];
                sharedMaxDelta[lidx] = max(sharedMaxDelta[lidx], sharedMaxDelta[lidx + stride]);
                sharedMinX[lidx] = min(sharedMinX[lidx], sharedMinX[lidx + stride]);
                sharedMaxX[lidx] = max(sharedMaxX[lidx], sharedMaxX[lidx + stride]);
                sharedMinY[lidx] = min(sharedMinY[lidx], sharedMinY[lidx + stride]);
                sharedMaxY[lidx] = max(sharedMaxY[lidx], sharedMaxY[lidx + stride]);
            }
            threadgroup_barrier(mem_flags::mem_threadgroup);
        }

        if (lidx == 0u) {
            uint count = (x1 - x0) * (y1 - y0);
            uint3 s = sharedSum[0];
            uchar r = uchar(clamp(int((float(s.x) / float(count)) + 0.5f), 0, 255));
            uchar g = uchar(clamp(int((float(s.y) / float(count)) + 0.5f), 0, 255));
            uchar b = uchar(clamp(int((float(s.z) / float(count)) + 0.5f), 0, 255));
            uchar luma = uchar((uint(r) * 299u + uint(g) * 587u + uint(b) * 114u + 500u) / 1000u);
            uint idx = tgid.y * p.gridCols + tgid.x;
            outLuma[idx] = luma;
            outRGB[idx * 3u + 0u] = r;
            outRGB[idx * 3u + 1u] = g;
            outRGB[idx * 3u + 2u] = b;
            fineOut[idx] = TileFineOut {
                sharedFinePx[0],
                sharedMaxDelta[0],
                sharedMinX[0],
                sharedMaxX[0],
                sharedMinY[0],
                sharedMaxY[0]
            };
        }
    }

    kernel void tile_diff_32x32(
        device const uchar* curRGB [[buffer(0)]],
        device const uchar* prevRGB [[buffer(1)]],
        device const uchar* curLuma [[buffer(2)]],
        device const uchar* prevLuma [[buffer(3)]],
        device atomic_uint* counts [[buffer(4)]],
        constant uint2& thresholds [[buffer(5)]],
        uint tid [[thread_position_in_grid]]
    ) {
        if (tid >= 1024u) return;
        int dl = abs(int(curLuma[tid]) - int(prevLuma[tid]));
        if (uint(dl) >= thresholds.x) {
            atomic_fetch_add_explicit(&counts[0], 1u, memory_order_relaxed);
        }
        uint o = tid * 3u;
        int dr = abs(int(curRGB[o]) - int(prevRGB[o]));
        int dg = abs(int(curRGB[o + 1u]) - int(prevRGB[o + 1u]));
        int db = abs(int(curRGB[o + 2u]) - int(prevRGB[o + 2u]));
        if (uint(max(dr, max(dg, db))) >= thresholds.y) {
            atomic_fetch_add_explicit(&counts[1], 1u, memory_order_relaxed);
        }
    }
    """
}
