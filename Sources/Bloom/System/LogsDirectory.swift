import BloomCore
import Foundation

/// `~/Library/Logs/Bloom/`, or the dev copy's own directory beside it, so the two copies never
/// write into each other's files.
enum LogsDirectory {
    static var url: URL {
        let directory = Store.databaseDirectoryName(forBundleIdentifier: Bundle.main.bundleIdentifier)
        return FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appending(path: "Logs/\(directory)")
    }
}
