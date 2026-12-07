import BloomCore
import Foundation
import Synchronization

/// Notices a frozen main thread while it is still frozen, and says which pane was laying out.
///
/// The policy, and the hang it was written for, are in `MainThreadStall`. This is the machinery:
/// a timer on a queue of its own posts a heartbeat to the main queue every tick and measures how
/// long ago the last one ran. Panes report entering and leaving layout through
/// `MeasuredHostingView`, so a report can name the panes mid pass and count each pane's passes
/// since the main thread last answered, which tells one endless pass from a loop of short ones.
///
/// A report goes to the unified log at fault level, which outlives a force quit:
/// `log show --last 1d --predicate 'subsystem == "be.spatie.bloom" AND category == "stalls"'`,
/// with `be.spatie.bloom.dev` for the dev copy. A sample goes beside `exceptions.log`, in
/// `LogsDirectory`. Only the detail and inspector panes are hosted by `MeasuredHostingView`, so
/// the report narrows a stall to one of those two and the sample names the view.
///
/// Always on. The cost is a timer tick and an empty main queue block a second, and two lock
/// round trips per pane layout pass.
enum StallWitness {
    private static let tick: DispatchTimeInterval = .seconds(1)
    private static let sampleSeconds = 3
    private static let keptSamples = 10
    private static let sampleExecutable = "/usr/bin/sample"

    private struct State {
        var lastBeat = SuspendingClock.now
        var stall = MainThreadStall()
        var panesInLayout: [String] = []
        var passesSinceBeat: [String: Int] = [:]
    }

    /// `SuspendingClock` because it stops while the Mac sleeps: a lid closed for an hour is not a
    /// main thread that was silent for an hour.
    private static let state = Mutex(State())
    private static let queue = DispatchQueue(label: "be.spatie.bloom.stall-witness", qos: .utility)
    private nonisolated(unsafe) static var timer: DispatchSourceTimer?

    @MainActor
    static func start() {
        guard timer == nil else { return }
        let source = DispatchSource.makeTimerSource(queue: queue)
        source.schedule(deadline: .now() + tick, repeating: tick)
        source.setEventHandler(handler: check)
        source.resume()
        timer = source
    }

    static func enterLayout(_ pane: String) {
        state.withLock {
            $0.panesInLayout.append(pane)
            $0.passesSinceBeat[pane, default: 0] += 1
        }
    }

    static func leaveLayout(_ pane: String) {
        state.withLock { current in
            guard let index = current.panesInLayout.lastIndex(of: pane) else { return }
            current.panesInLayout.remove(at: index)
        }
    }

    private static func check() {
        DispatchQueue.main.async(execute: beat)
        let (action, silence, panes, passes) = state.withLock { current in
            let silence = SuspendingClock.now - current.lastBeat
            let action = current.stall.observe(silence: silence)
            return (action, silence, current.panesInLayout, current.passesSinceBeat)
        }
        switch action {
        case .none: return
        case .report: report(silence: silence, panes: panes, passes: passes)
        case .sample: takeSample(silence: silence)
        }
    }

    private static func beat() {
        state.withLock {
            $0.lastBeat = SuspendingClock.now
            $0.passesSinceBeat.removeAll()
        }
    }

    private static func report(silence: Duration, panes: [String], passes: [String: Int]) {
        let inLayout = panes.isEmpty ? "no pane" : panes.joined(separator: " > ")
        let counted = passes.isEmpty
            ? "none"
            : passes.sorted { $0.value > $1.value }.map { "\($0.key) \($0.value)" }.joined(separator: ", ")
        Log.stalls.fault(
            "Main thread silent for \(silence.components.seconds, privacy: .public)s. In layout: \(inLayout, privacy: .public). Layout passes since it last answered: \(counted, privacy: .public)"
        )
    }

    private static func takeSample(silence: Duration) {
        let directory = LogsDirectory.url
        let file = directory.appending(path: MainThreadStall.sampleName(at: .now))
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            pruneSamples(in: directory)
            let process = Process()
            process.executableURL = URL(fileURLWithPath: sampleExecutable)
            process.arguments = [
                String(ProcessInfo.processInfo.processIdentifier), String(sampleSeconds), "-file", file.path,
            ]
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            try process.run()
            Log.stalls.fault(
                "Main thread still silent after \(silence.components.seconds, privacy: .public)s, sampling to \(file.path, privacy: .public)"
            )
        } catch {
            Log.stalls.error("Could not sample the stall: \(error.localizedDescription, privacy: .public)")
        }
    }

    private static func pruneSamples(in directory: URL) {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: directory.path)) ?? []
        for name in MainThreadStall.samplesToPrune(names, keeping: keptSamples - 1) {
            do {
                try FileManager.default.removeItem(at: directory.appending(path: name))
            } catch {
                Log.stalls.error("Could not remove the old sample \(name, privacy: .public): \(error.localizedDescription, privacy: .public)")
            }
        }
    }
}
