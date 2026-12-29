import CoreImage
import Foundation
import ImageIO
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Shared luma decoding helper for SecureFieldMaskTests and StarDiveSamplingTests.
enum MaskTests {
    /// Decoded luma of a JPEG.
    static func luma(_ jpeg: Data) -> (w: Int, h: Int, px: [UInt8]) {
        let src = CGImageSourceCreateWithData(jpeg as CFData, nil)!
        let cg = CGImageSourceCreateImageAtIndex(src, 0, nil)!
        let w = cg.width, h = cg.height
        var rgba = [UInt8](repeating: 0, count: w * h * 4)
        let ctx = CGContext(data: &rgba, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4, space: CGColorSpaceCreateDeviceRGB(),
                            bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
        ctx.draw(cg, in: CGRect(x: 0, y: 0, width: w, height: h))
        var out = [UInt8](repeating: 0, count: w * h)
        for i in 0..<(w * h) {
            let r = Int(rgba[i * 4]) * 77
            let g = Int(rgba[i * 4 + 1]) * 150
            let b = Int(rgba[i * 4 + 2]) * 29
            out[i] = UInt8((r + g + b) >> 8)
        }
        return (w, h, out)
    }
}
