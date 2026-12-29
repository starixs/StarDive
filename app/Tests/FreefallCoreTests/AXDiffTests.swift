import Foundation
import FreefallCore
import Testing

@Suite struct AXDiffTests {
    private struct ParityFixture: Codable {
        let frame: [Int]
        let max_nodes: Int
        let move_threshold_norm: Int
        let snapshot_1: AXTreeNode
        let snapshot_2: AXTreeNode
        let expected_pruned_1: [PrunedAXNode]
        let expected_diff_1: [String]
        let expected_diff_2: [String]
    }

    @Test func swiftAXDiffMatchesGoldenCrossPlatformFixture() throws {
        let testFile = URL(fileURLWithPath: #filePath)
        let repoRoot = testFile.deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let fixtureURL = repoRoot.appendingPathComponent("tests/fixtures/ax_diff_parity.json")
        let data = try Data(contentsOf: fixtureURL)
        let fixture = try JSONDecoder().decode(ParityFixture.self, from: data)

        let pruned1 = AXDiff.prune(
            fixture.snapshot_1,
            frameWidth: fixture.frame[0],
            frameHeight: fixture.frame[1],
            maxNodes: fixture.max_nodes
        )
        #expect(pruned1 == fixture.expected_pruned_1)

        var tracker = AXDiffTracker(moveThresholdNorm: fixture.move_threshold_norm)
        #expect(tracker.update(pruned1) == fixture.expected_diff_1)
        #expect(tracker.update(pruned1).isEmpty)

        let pruned2 = AXDiff.prune(
            fixture.snapshot_2,
            frameWidth: fixture.frame[0],
            frameHeight: fixture.frame[1],
            maxNodes: fixture.max_nodes
        )
        #expect(tracker.update(pruned2) == fixture.expected_diff_2)
    }

    @Test func swiftAXDiffHardeningMatchesCrossPlatformContract() {
        let root = AXTreeNode(role: "AXWindow", rect: [0, 0, 100, 100], children: [
            AXTreeNode(role: "AXStaticText", title: "OffscreenLabel", rect: [140, 10, 10, 10]),
            AXTreeNode(role: "field", rect: [10, 10, 20, 10]),
            AXTreeNode(role: "AXButton", rect: [10, 30, 20, 10], children: [
                AXTreeNode(role: "AXStaticText", title: "HiddenLabel", visible: false, rect: [10, 30, 10, 10]),
                AXTreeNode(role: "AXStaticText", title: "ZeroLabel", rect: [10, 30, 0, 10]),
                AXTreeNode(role: "AXLink", value: "https://example.invalid/?token=secret", rect: [10, 30, 10, 10]),
            ]),
            AXTreeNode(role: "AXLink", label: "https://example.invalid/?token=demo", rect: [40, 30, 20, 10]),
            AXTreeNode(role: "AXTextField", title: "Secret", value: "TopSecret", secure: true, rect: [10, 50, 20, 10]),
        ])
        let pruned = AXDiff.prune(root, frameWidth: 100, frameHeight: 100)
        #expect(pruned.contains { $0.role == "textfield" && $0.name.isEmpty })
        #expect(pruned.contains { $0.role == "button" && $0.name.isEmpty })
        #expect(pruned.contains { $0.role == "link" && $0.name.isEmpty })
        #expect(!pruned.contains { $0.value.contains("TopSecret") || $0.name.contains("example.invalid") || $0.name.contains("Label") })

        // C4: cumulative 10-unit drift triggers update once delta > 12.
        var tracker = AXDiffTracker(moveThresholdNorm: 12)
        #expect(tracker.update([PrunedAXNode(role: "button", name: "Go", value: "", enabled: true, layer: "", x: 10, y: 50)]) == ["+c1 button \"Go\" @10,50"])
        #expect(tracker.update([PrunedAXNode(role: "button", name: "Go", value: "", enabled: true, layer: "", x: 20, y: 50)]).isEmpty)
        #expect(tracker.update([PrunedAXNode(role: "button", name: "Go", value: "", enabled: true, layer: "", x: 30, y: 50)]) == ["~c1 button \"Go\" @30,50"])
    }
}
