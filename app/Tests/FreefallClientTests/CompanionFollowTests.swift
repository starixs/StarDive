import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient

@MainActor
struct CompanionFollowTests {
    @Test(arguments: [30, 60, 120])
    func followsAndSettlesWithoutPassingTheTarget(_ fps: Int) {
        let model = BuddyModel(initialPointer: .zero)
        let offset = model.pose.tip
        let start = BuddyModel.now
        model.advance(pointer: .zero, now: start)
        for frame in 1...(fps / 2) {
            let t = Double(frame) / Double(fps)
            model.advance(pointer: CGPoint(x: 1200 * t, y: -600 * t), now: start + t)
        }
        let end = CGPoint(x: 600, y: -300)
        let goal = CGPoint(x: end.x + offset.x, y: end.y + offset.y)
        let lag = (goal.x - model.pose.tip.x) / 1200
        #expect(lag >= 0 && lag < 0.060)
        var crossed = false
        for frame in 1...(fps / 2) {
            model.advance(pointer: end, now: start + 0.5 + Double(frame) / Double(fps))
            crossed = crossed || model.pose.tip.x > goal.x || model.pose.tip.y < goal.y
        }
        #expect(!crossed)
        #expect(abs(model.pose.tip.x - goal.x) <= 0.05)
        #expect(abs(model.pose.tip.y - goal.y) <= 0.05)
        #expect(model.velocity == .zero)
        #expect(model.isIdleStatic)
    }

    @Test func aCloserTargetDoesNotInheritSpeedPastItsPosition() {
        let model = BuddyModel(initialPointer: .zero)
        let origin = model.pose.tip
        let start = BuddyModel.now
        model.advance(pointer: CGPoint(x: 500, y: 0), now: start)
        let nearer = CGPoint(x: model.pose.tip.x - origin.x + 2, y: 0)
        model.advance(pointer: nearer, now: start + 1.0 / 60)
        #expect(model.pose.tip.x <= nearer.x + origin.x)
        #expect(model.velocity.x == 0)
    }
}
