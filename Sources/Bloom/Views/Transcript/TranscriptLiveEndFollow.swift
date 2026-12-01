import AppKit
import BloomCore
import QuartzCore
import SwiftUI

/// The display clock of the travel to the live end. It moves nothing and decides nothing.
///
/// **The travel is the table's.** Content landing under a reader at the end opens a trail in
/// `TranscriptScrollState`, the table draws the view that far short of the end, and each frame
/// here closes it by a step. See `TranscriptFollow` for the rules of the approach.
///
/// It used to write the clip view itself, at display rate, beside the table's own placement, and
/// to guess from the origin whether the reader had moved: a mark, a shrink credit and a flag saying
/// whose gap it was, which a fold, a rounding or a clamp each read as a reader leaving. A reader
/// leaving is now a move the table attributes, and two writers are one.
///
/// ## Why this is not a `withAnimation` on the scroll position
///
/// A state write per frame would rebuild the list's body while a turn streams. Nothing here writes
/// SwiftUI state.
///
/// ## What keeps it off
///
/// Reduce Motion, through `TranscriptFollow.travels`, and a window or a column that is not in
/// front, because a display link in a backgrounded app is the battery bug `ActivityDot` measured.
/// Off, no trail is ever opened, and the end is the instant pin it always was. Turned off mid
/// travel, the travel is settled at once: a trail with no clock is a view left short of the end.
@MainActor
final class TranscriptLiveEndFollower {
    /// Weak, because the scroll view belongs to the view hierarchy and holding it here would keep
    /// a pane's worth of realised rows alive after the pane has gone. Only the display link is
    /// taken from it.
    weak var scrollView: NSScrollView? { didSet { if scrollView !== oldValue { stop() } } }

    var travels = true { didSet { haltUnlessTravelling() } }
    /// The two lifetimes are independent: a retained column may be hidden in an active window.
    /// Keeping them here lets the tiny window activity signal change the follower without
    /// invalidating the transcript list's body on every app switch.
    var isColumnActive = false { didSet { haltUnlessTravelling() } }
    var isWindowActive = false { didSet { haltUnlessTravelling() } }

    /// Whether a travel may run now. The table opens no trail when it may not.
    var travelsNow: Bool { travels && isColumnActive && isWindowActive && scrollView != nil }

    /// One frame of the travel, by the seconds since the last one, answering whether there is any
    /// travel left. See `TranscriptTableController.advanceTravel`.
    var onFrame: (@MainActor (Double) -> Bool)?
    /// Ends the travel at once, the view put at the end. See `TranscriptTableController.settleTravel`.
    var onHalt: (@MainActor () -> Void)?

    private var link: CADisplayLink?
    private var lastFrame: CFTimeInterval = 0

    /// A trail has been opened: the clock runs until it is closed.
    func wake() {
        guard link == nil, travelsNow, let scrollView else { return }
        lastFrame = CACurrentMediaTime()
        let created = scrollView.contentView.displayLink(target: self, selector: #selector(step))
        created.add(to: .main, forMode: .common)
        link = created
    }

    /// Stops the clock and settles whatever travel was under way, so nothing is left short of the
    /// end with no clock to close it.
    func stop() {
        link?.invalidate()
        link = nil
        onHalt?()
    }

    private func haltUnlessTravelling() {
        if !travelsNow { stop() }
    }

    @objc private func step(_ sender: CADisplayLink) {
        MainActor.assumeIsolated { advance(at: CACurrentMediaTime()) }
    }

    /// The display clock is explicit so an offscreen probe can exercise the real travel.
    func advance(at now: CFTimeInterval) {
        let elapsed = now - lastFrame
        lastFrame = now
        let isTravelling = onFrame?(elapsed) ?? false
        if !isTravelling {
            link?.invalidate()
            link = nil
        }
    }
}
