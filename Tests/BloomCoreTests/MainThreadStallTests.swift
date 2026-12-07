import Testing
import Foundation
@testable import BloomCore

@Suite("Main thread stall")
struct MainThreadStallTests {
    private let belowReport = MainThreadStall.reportAfter - .seconds(1)
    private let pastSample = MainThreadStall.sampleAfter + .seconds(1)

    @Test func aShortSilenceIsNotAStall() {
        var stall = MainThreadStall()
        let action = stall.observe(silence: belowReport)
        #expect(action == .none)
    }

    @Test func aStallIsReportedOnceThenSampledOnce() {
        var stall = MainThreadStall()
        let first = stall.observe(silence: MainThreadStall.reportAfter)
        let stillBelowSample = stall.observe(silence: MainThreadStall.reportAfter)
        let pastSampling = stall.observe(silence: pastSample)
        let later = stall.observe(silence: pastSample + .seconds(30))
        #expect(first == .report)
        #expect(stillBelowSample == .none)
        #expect(pastSampling == .sample)
        #expect(later == .none)
    }

    /// A tick that arrives late may see a silence already past both thresholds: the report still
    /// comes first, so the log names the panes before `sample` freezes the process to read it.
    @Test func aLateFirstTickReportsBeforeSampling() {
        var stall = MainThreadStall()
        let first = stall.observe(silence: pastSample)
        let second = stall.observe(silence: pastSample)
        #expect(first == .report)
        #expect(second == .sample)
    }

    @Test func aStallThatClearsIsReportedAgainNextTime() {
        var stall = MainThreadStall()
        _ = stall.observe(silence: pastSample)
        _ = stall.observe(silence: pastSample)
        _ = stall.observe(silence: belowReport)
        let next = stall.observe(silence: MainThreadStall.reportAfter)
        #expect(next == .report)
    }

    @Test func pruningKeepsTheNewestSamplesAndIgnoresOtherFiles() {
        let names = [
            "stall-2026-12-07T061900.txt", "exceptions.log", "stall-2026-12-05T101010.txt",
            "stall-2026-12-07T174400.txt",
        ]
        let pruned = MainThreadStall.samplesToPrune(names, keeping: 2)
        #expect(pruned == ["stall-2026-12-05T101010.txt"])
    }

    @Test func sampleNamesSortByTime() {
        let earlier = MainThreadStall.sampleName(at: Date(timeIntervalSince1970: 1_000_000))
        let later = MainThreadStall.sampleName(at: Date(timeIntervalSince1970: 2_000_000))
        #expect(earlier < later)
        #expect(!earlier.contains(":"))
    }
}
