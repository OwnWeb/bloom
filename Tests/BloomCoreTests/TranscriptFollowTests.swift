import Testing
import Foundation
@testable import BloomCore

@Suite("Following the live end")
struct TranscriptFollowTests {
    private static let frame = 1.0 / 120

    /// Dropped rather than slowed, like every other movement in this app. What is left is the
    /// instant pin the transcript has always had, which is a whole answer rather than a degraded
    /// one, so this is a Bool and not an absent settle the way `TranscriptMotion.arrival` is.
    @Test("Reduce Motion is owed no travel")
    func reduceMotion() {
        #expect(TranscriptFollow.travels(reduceMotion: false))
        #expect(!TranscriptFollow.travels(reduceMotion: true))
    }

    // MARK: - What arrives

    @Test("only what lands below the top of the pane is an arrival")
    func arrivalBelowTheLine() {
        #expect(TranscriptFollow.arrivedBelow(documentGrew: 60, lineMoved: 0) == 60)
        // History put back above the tail moves that row by everything it added.
        #expect(TranscriptFollow.arrivedBelow(documentGrew: 2_266, lineMoved: 2_266) == 0)
        // A row above remeasured while a row lands below: only the row below is travelled.
        #expect(TranscriptFollow.arrivedBelow(documentGrew: 90, lineMoved: 30) == 60)
        #expect(TranscriptFollow.arrivedBelow(documentGrew: 40, lineMoved: nil) == 0)
        #expect(TranscriptFollow.arrivedBelow(documentGrew: -40, lineMoved: 0) == 0)
    }

    /// Measured in the lab: rows measured above the reader moved the top row by their height to
    /// within a fraction of a point, and each remainder was a travel that stopped the measuring.
    @Test("a remainder under half a point is rounding, not an arrival")
    func roundingIsNotAnArrival() {
        #expect(TranscriptFollow.arrivedBelow(documentGrew: 2_266.33, lineMoved: 2_266) == 0)
        #expect(TranscriptFollow.arrivedBelow(documentGrew: 0.4, lineMoved: 0) == 0)
        #expect(TranscriptFollow.arrivedBelow(documentGrew: 28, lineMoved: 0.25) == 27.75)
    }

    @Test("a message and activity line travel their full height without an initial jump")
    func sendsDoNotSkipTheFirstPartOfTheirTravel() {
        #expect(TranscriptFollow.trail(gap: 0, grew: 84) == 84)
    }

    @Test("nothing arriving is nothing to travel")
    func noGrowthNoTrail() {
        #expect(TranscriptFollow.trail(gap: 0, grew: 0) == 0)
        #expect(TranscriptFollow.trail(gap: 10, grew: -30) == 10)
    }

    /// The coalescing rule, and the reason this is an approach rather than an animation with a
    /// length: a second arrival mid travel moves the target and leaves the travel alone.
    @Test("an arrival mid travel adds to the travel rather than starting it again")
    func doesNotRestartMidTravel() {
        #expect(TranscriptFollow.trail(gap: 40, grew: 22) == 62)
    }

    /// A tool result unfolding, or a long answer landing whole. Travelling all of that would be a
    /// tour of what just arrived rather than a settle onto it.
    @Test("a tall arrival is capped rather than travelled in full")
    func capsTheTakeBack() {
        #expect(TranscriptFollow.trail(gap: 0, grew: 4_000) == TranscriptFollow.takeBack)
        #expect(TranscriptFollow.trail(gap: 60, grew: 60) == TranscriptFollow.takeBack)
    }

    /// Enough arrivals in a row would otherwise put the view further from the end than the travel
    /// was ever willing to go.
    @Test("arrivals mid travel cannot open the travel past the take-back")
    func arrivalsAreCapped() {
        var gap = 40.0
        for _ in 0..<20 {
            gap = TranscriptFollow.trail(gap: gap, grew: 400)
            #expect(gap <= TranscriptFollow.takeBack)
        }
    }

    /// The pill is drawn from a measurement that can be a frame stale, so a full take-back has to
    /// still read as being at the end by the same rule the pill uses.
    @Test("a full take-back still counts as being at the end")
    func takeBackStaysBelowTheThreshold() {
        let end = 10_000.0
        #expect(ScrollEnd.isAtEnd(
            contentHeight: end + 700, viewportHeight: 700, offset: end - TranscriptFollow.takeBack
        ))
    }

    // MARK: - The travel itself

    @Test("a view already at the end has nothing to close")
    func restsAtTheEnd() {
        #expect(TranscriptFollow.closing(gap: 0, frame: Self.frame) == 0)
        #expect(TranscriptFollow.closing(gap: 0.2, frame: Self.frame) == 0)
    }

    @Test("the gap closes, monotonically, and arrives")
    func closesTheGap() {
        var gap = TranscriptFollow.takeBack
        var frames = 0
        while gap > 0, frames < 240 {
            let next = TranscriptFollow.closing(gap: gap, frame: Self.frame)
            #expect(next < gap)
            #expect(next == 0 || next > TranscriptFollow.arrived)
            gap = next
            frames += 1
        }
        #expect(gap == 0)
        // A quarter of a second at 120Hz is thirty frames, and this is the same quarter of a
        // second the jump pill's travel takes. Generous on both sides: what is being held down is
        // that it is neither instant nor an effect.
        #expect(frames > 4)
        #expect(frames < 60)
    }

    /// Most of the movement early and the rest of it arriving, which is what makes a short travel
    /// read as a settle rather than as a slide.
    @Test("most of the distance goes in the first third")
    func frontLoaded() {
        var gap = TranscriptFollow.takeBack
        // A twelfth of a second, which is a third of the quarter second the whole travel takes.
        for _ in 0..<10 { gap = TranscriptFollow.closing(gap: gap, frame: Self.frame) }
        #expect((TranscriptFollow.takeBack - gap) / TranscriptFollow.takeBack > 0.5)
    }

    /// A display link starved by a layout pass over a long transcript hands back the whole gap
    /// since the last frame. Integrating that literally is the teleport this exists to replace.
    @Test("a late frame is not a licence to teleport")
    func clampsALateFrame() {
        let late = TranscriptFollow.closing(gap: TranscriptFollow.takeBack, frame: 4)
        let ordinary = TranscriptFollow.closing(gap: TranscriptFollow.takeBack, frame: TranscriptFollow.longestFrame)
        #expect(late == ordinary)
        #expect(late > 0)
    }

    /// The offset goes to a clip view whose origin is snapped to the backing store, so a step
    /// under a pixel is read back as no step at all and the same step is computed again for ever.
    /// Filmed against a real scroll view: the travel sat a point and a half short and stayed
    /// there. Every step from here to the end has to be worth at least a pixel.
    @Test("the last point closes rather than halving forever")
    func closesTheLastPoint() {
        var gap = 1.5
        var steps = 0
        while gap > 0, steps < 10 {
            let next = TranscriptFollow.closing(gap: gap, frame: Self.frame)
            #expect(gap - next >= min(gap, TranscriptFollow.smallestStep) - 0.000_1)
            gap = next
            steps += 1
        }
        #expect(gap == 0)
        #expect(steps <= 2)
    }

    @Test("a frame of no time at all closes nothing")
    func zeroFrame() {
        #expect(TranscriptFollow.closing(gap: 40, frame: 0) == 40)
        #expect(TranscriptFollow.closing(gap: 40, frame: -1) == 40)
    }

    /// The lag a steadily growing tail settles at is `rate * timeConstant`, and it has to stay
    /// under the threshold that puts the jump pill up, or following a turn would offer to take
    /// the reader to where they already are.
    @Test("a streaming tail is followed without ever looking scrolled away")
    func steadyGrowthStaysAtTheEnd() {
        let end = 10_000.0
        var gap = 0.0
        // Six hundred points a second is faster than any agent prints: about a line of prose
        // every thirty milliseconds.
        let rate = 600.0
        for _ in 0..<600 {
            gap = TranscriptFollow.trail(gap: gap, grew: rate * Self.frame)
            gap = TranscriptFollow.closing(gap: gap, frame: Self.frame)
            #expect(ScrollEnd.isAtEnd(contentHeight: end + 700, viewportHeight: 700, offset: end - gap))
        }
        // And it is genuinely following rather than sitting still: the lag settles at about
        // `rate * timeConstant` and never runs away.
        #expect(gap > 0)
        #expect(gap < TranscriptFollow.takeBack)
    }

    /// **The stranding, which was the "it stops following half way through a turn" report.** A
    /// stored row replacing the tail with a taller block, or one starved frame, opens more than
    /// the pill's threshold in a single step. That is caught up, a take-back short so the rest is
    /// still something the eye can follow.
    @Test("a travel fallen behind is caught up to a take-back, then travelled")
    func catchingUpLeavesATravel() {
        let jumped = TranscriptFollow.closing(gap: 4_000, frame: Self.frame)
        #expect(jumped == TranscriptFollow.takeBack)
        let next = TranscriptFollow.closing(gap: jumped, frame: Self.frame)
        #expect(next < jumped)
        #expect(next > 0)
    }
}
