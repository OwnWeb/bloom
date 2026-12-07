import Foundation

/// What the stall witness does about a main thread that has stopped answering.
///
/// **The bug it exists for.** On 7 December the installed app froze twice, for 231 and then 82
/// seconds, with the main thread spinning in SwiftUI's graph update and no frame of Bloom's own
/// below `MeasuredHostingView.layout()`, which every pane shares. macOS wrote a hang report each
/// time, but a hang report samples one second, after the fact, ten times a second, and the owner
/// force quit the app before anything better could be taken. Nothing said which pane was looping.
///
/// So a watchdog off the main thread asks this, once a tick, how long the main thread has been
/// silent: past `reportAfter` it logs which panes are mid layout, and past `sampleAfter` it runs
/// `sample` on its own process, once for each stall, while the stall is still happening.
public struct MainThreadStall: Sendable, Equatable {
    public enum Action: Sendable, Equatable {
        case none
        case report
        case sample
    }

    /// Long enough that a heavy but finite pass (a large transcript opening) is not a stall.
    public static let reportAfter: Duration = .seconds(5)
    /// Later than the report, so a stall that clears by itself costs a log line and no sample.
    public static let sampleAfter: Duration = .seconds(10)

    private var reported = false
    private var sampled = false

    public init() {}

    /// The one action this tick owes, given how long the main thread has been silent. A silence
    /// shorter than `reportAfter` ends the stall, so the next one is reported and sampled afresh.
    public mutating func observe(silence: Duration) -> Action {
        guard silence >= Self.reportAfter else {
            reported = false
            sampled = false
            return .none
        }
        if !reported {
            reported = true
            return .report
        }
        if silence >= Self.sampleAfter, !sampled {
            sampled = true
            return .sample
        }
        return .none
    }

    /// The samples to delete so that only the newest `keeping` remain. Names carry a sortable
    /// timestamp, so their order is their age.
    public static func samplesToPrune(_ names: [String], keeping: Int) -> [String] {
        let samples = names.filter { $0.hasPrefix(samplePrefix) && $0.hasSuffix(sampleSuffix) }.sorted()
        return Array(samples.dropLast(keeping))
    }

    public static func sampleName(at date: Date) -> String {
        let stamp = date.ISO8601Format(.iso8601.year().month().day().time(includingFractionalSeconds: false))
            .replacingOccurrences(of: ":", with: "")
        return "\(samplePrefix)\(stamp)\(sampleSuffix)"
    }

    static let samplePrefix = "stall-"
    static let sampleSuffix = ".txt"
}
