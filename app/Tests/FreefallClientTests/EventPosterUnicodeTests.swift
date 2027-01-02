import Testing
@testable import FreefallClient

/// Background (per-PID) Unicode input is delivered one scalar per event;
/// system-wide input keeps the whole string in a single event.
@Suite struct EventPosterUnicodeTests {
    @Test func backgroundUnicodeIsSplitPerScalar() {
        #expect(CGEventPoster.unicodeChunks("ab😀", perScalar: true) == ["a", "b", "😀"])
        #expect(CGEventPoster.unicodeChunks("", perScalar: true) == [])
    }

    @Test func systemUnicodeKeepsTheWholeString() {
        #expect(CGEventPoster.unicodeChunks("ab😀", perScalar: false) == ["ab😀"])
    }
}
