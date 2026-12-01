import Foundation

/// How the transcript keeps up with content arriving at the live end.
///
/// **This is about the reader who is already at the end.** Somebody who has scrolled up to read
/// something is nobody's business but their own: the table checks the exact end, the jump pill
/// says there is more below, and nothing here ever moves a view that somebody else has taken. That
/// one rule is what makes the rest of this safe.
///
/// ## The travel is a trail, and whose it is is not a guess
///
/// What arrives under a reader at the end opens a trail, how far short of the end the view is
/// drawn, held in `TranscriptScrollState` and closed frame by frame. Whether the reader has
/// scrolled away used to be read off the clip view against a mark, and a fold, a rounding or a
/// clamp read as a reader leaving; it is an attributed move now, which ends the travel. A travel
/// that has fallen behind, a tall block replacing the tail or one starved frame, is caught up
/// rather than given up: the following used to stop there for the rest of the turn.
///
/// ## Why a settle rather than a step per row
///
/// A line landing under a reader who is at the end used to put the view at the end in a single
/// frame, and what that reads as is the whole conversation jolting upwards by a row. The eye is
/// mid sentence and the sentence moves. A short travel over the same distance says the same thing
/// and lets the eye ride it.
///
/// ## Why an exponential approach rather than a curve with a length
///
/// Because the target moves. A delta is a handful of characters arriving many times a second, and
/// an animation with a start, an end and a duration has to be restarted every time the end of the
/// content moves, which is an animation that never arrives. An exponential approach has no
/// duration to restart: it is a rule about this frame only, so a growth that lands mid travel
/// simply moves the target and the same travel carries on towards the new one. That is the whole
/// of the coalescing, and there is no window to tune.
///
/// The lag it settles at is worth stating, because it is what stops this needing a rate limit of
/// its own. Content growing steadily at `r` points a second leaves the view `r * timeConstant`
/// points behind, so at a fifth of a second per line of prose the view trails by a couple of
/// points, and it would take growth of well over a thousand points a second to trail by the
/// `ScrollEnd.threshold` used for near-end behavior. Nothing an agent prints does that.
public enum TranscriptFollow {
    /// How far back the view is put when content lands under a reader who is at the end, in
    /// points, and therefore how much travel there is to watch.
    ///
    /// **Three quarters of `ScrollEnd.threshold`, and it is a ceiling rather than a distance.** A
    /// row is put back by its own height so that what the eye was reading stays where it was, but
    /// a tool result unfolding or a forty line answer landing whole would otherwise put the reader
    /// most of a pane behind and then drag them through it, which is a tour rather than a settle.
    /// Capped here, the far end of a tall row's arrival is what gets travelled and the rest of it
    /// is simply where it lands.
    ///
    /// Under the threshold rather than at it, because the pill is drawn from a measurement that
    /// can be a frame stale: at exactly the threshold a full take-back would read as "not at the
    /// end" for as long as it took to travel, and the offer to jump to the newest row would blink
    /// on every line that arrived.
    public static let takeBack: Double = ScrollEnd.threshold * 0.75

    /// How quickly the view closes the gap, as the time constant of the approach.
    ///
    /// **Was a twentieth of a second, and that was too quick to read.** The arithmetic was right
    /// and the premise was wrong: a full `takeBack` of 72 points did settle in about a quarter of
    /// a second, but a single tool row arriving only grows the content by about 28 points, and 28
    /// points closed on a twentieth of a second time constant is over in roughly 150 milliseconds.
    /// What that looks like is the jump it was written to replace. The owner's report, watching
    /// real turns, was that the transcript still went "suddenly to the bottom without any
    /// animation".
    ///
    /// Nearly a tenth of a second instead, which puts an ordinary row's travel at about a quarter
    /// of a second, including for a full take-back. Longer than this and the view is visibly
    /// behind the words, which is the failure in the other direction.
    public static let timeConstant: Double = 0.09

    /// Within this many points the travel is over. Half a point is under a pixel on every display
    /// this app runs on, so the last of the approach is spent rather than watched.
    public static let arrived: Double = 0.5

    /// The smallest step worth taking, in points.
    ///
    /// **A device pixel, because a step smaller than one is not a step.** The offset this hands
    /// back is written to a clip view whose origin is snapped to the backing store, and read back
    /// on the next frame it is the same number it was: an exponential approach spends its last
    /// point and a half in steps of a fifth of one, every one of which snaps back to where it
    /// started. Measured against a real hosted scroll view, the travel stopped a point and a half
    /// short and stayed there for as long as the link was up, which also means it never reported
    /// itself as arrived and never handed the live end back.
    ///
    /// Never more than what is left, so this cannot overshoot the end.
    public static let smallestStep: Double = 1

    /// The longest frame this will integrate over.
    ///
    /// A display link that has been starved, by a layout pass over a long transcript or by the
    /// machine being busy, hands back the whole of the gap since the last frame. Integrating that
    /// literally would jump most of the remaining distance in one step, which is the teleport this
    /// exists to replace, so a late frame is treated as an ordinary one.
    public static let longestFrame: Double = 1.0 / 30

    /// Whether this travel is owed at all.
    ///
    /// Reduce Motion drops it rather than slowing it, which is what `TranscriptMotion` does with
    /// every other movement in this app and for the same reason: the setting is about movement,
    /// and there is no slower version of following a turn worth having. With the travel dropped
    /// the transcript keeps the instant pin it has always had, which is not a degraded answer.
    public static func travels(reduceMotion: Bool) -> Bool {
        !reduceMotion
    }

    /// The gap a travel leaves after this frame, in points short of the end.
    ///
    /// Past `ScrollEnd.threshold` the travel has fallen behind, and is jumped rather than
    /// abandoned. To `takeBack` rather than to the end, so that the last of it is still something
    /// the eye can follow: this is what the same arrival would have looked like had every frame
    /// been on time. The last half point is spent rather than watched, which is also what stops
    /// the approach from asymptoting forever and holding the display link open.
    public static func closing(gap: Double, frame: Double) -> Double {
        guard gap > arrived else { return 0 }
        guard gap <= ScrollEnd.threshold else { return takeBack }
        let elapsed = min(max(frame, 0), longestFrame)
        guard elapsed > 0 else { return gap }
        let travelled = max(gap * (1 - exp(-elapsed / timeConstant)), min(gap, smallestStep))
        let left = gap - travelled
        return left <= arrived ? 0 : left
    }

    /// Of what the document grew by, what landed below the row at the top of the pane, which is
    /// the only part that is content arriving. Growth above that row moves it down by as much, and
    /// is history put back behind the tail or a row above remeasured: travelled, it slid the text
    /// down and back up again. Nought when that row has gone, a list rebuilt rather than content
    /// arriving, and nought under half a point: a row's top is laid out on whole points and its
    /// height is not, and that remainder opened a travel of a fraction of a point after every
    /// batch of rows measured above the reader. Each one moved the clip view, which stopped the
    /// measuring for 150 ms, and a long conversation took a third longer to arrive.
    public static func arrivedBelow(documentGrew: Double, lineMoved: Double?) -> Double {
        guard let lineMoved, documentGrew > 0 else { return 0 }
        let below = documentGrew - max(0, lineMoved)
        return below > arrived ? below : 0
    }

    /// The gap once content has grown under a view travelling to the end: what arrived is added
    /// to the travel, so the text the eye was on stays put, and capped at `takeBack` past the
    /// threshold, so a tall arrival is a settle rather than a tour. See `takeBack`.
    public static func trail(gap: Double, grew: Double) -> Double {
        guard grew > 0 else { return gap }
        let trailing = gap + grew
        return trailing > ScrollEnd.threshold ? takeBack : trailing
    }
}
