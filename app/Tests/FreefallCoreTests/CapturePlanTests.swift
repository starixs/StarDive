import Testing
@testable import FreefallCore

@Suite struct CapturePlanTests {
    @Test func onlySingleScreenCaptureModeIsSupported() {
        #expect(CaptureMode.defaultMode == .screen)
        #expect(CaptureMode.allCases == [.screen])
        #expect(CaptureMode.resolve(nil) == .screen)
        #expect(CaptureMode.resolve("screen") == .screen)
        #expect(CaptureMode.resolve("app") == nil)
        #expect(CaptureMode.resolve("everything") == nil)
    }

    @Test func maskKeepsOnlyWindowsOnThisDisplay() {
        // 1512x982 pt display at 2x, frames 1280x831 px.
        let d = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2)
        let m = Mapping(shotW: 1280, shotH: 831, display: d)
        let rects = CaptureSource.maskRects(windows: [
            (x: 1052, y: 570, w: 420, h: 372),  // on this display
            (x: 1400, y: 900, w: 300, h: 300),  // partly off this display: clipped
            (x: -1600, y: 0, w: 800, h: 600),   // on a display to the left: dropped
        ], mapping: m)
        #expect(rects.count == 2)
        #expect(rects[0][0] == 890 && rects[0][1] == 482)
        #expect(rects[0][0] + rects[0][2] <= 1280 && rects[0][1] + rects[0][3] <= 831)
        #expect(rects[1][0] + rects[1][2] == 1280 && rects[1][1] + rects[1][3] == 831)
        #expect(CaptureSource.maskRects(windows: [], mapping: m).isEmpty)
    }

    @Test func processIdentityDetectsExitAndPidReuse() {
        let bound = ProcessIdentity(pid: 4242, startSec: 1_700_000_000, startUsec: 5)
        #expect(ProcessIdentity.stillBound(bound, current: bound))
        #expect(!ProcessIdentity.stillBound(bound, current: nil))
        let reused = ProcessIdentity(pid: 4242, startSec: 1_700_000_900, startUsec: 1)
        #expect(!ProcessIdentity.stillBound(bound, current: reused))
    }
}
