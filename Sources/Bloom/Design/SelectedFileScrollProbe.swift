import AppKit
import BloomCore
import SwiftUI

#if DEBUG
/// Scrolls one selected file, a different layout from the review `ReviewNavigationProbe` covers.
/// A lazy stack there guessed the height of rows taller than the pane and was wrong by thousands of
/// points, so what is held here is that the height never moves.
@MainActor
enum SelectedFileScrollProbe {
    private static let step: CGFloat = 37

    static func run(directory: String, check: (Bool, String) -> Void) async {
        let app = AppModel()
        let model = WorkspaceModel(
            workspace: Workspace(repoID: .new(), name: "Selected", branch: "main",
                                 path: directory + "/selected", baseBranch: "main"),
            app: app
        )
        await model.refreshChanges()
        guard let file = model.reviewFiles.first else {
            check(false, "selected file fixture has no changed file")
            return
        }
        for size in [NSSize(width: 1100, height: 760), NSSize(width: 820, height: 480), NSSize(width: 460, height: 620)] {
            await scroll(file, in: model, size: size, check: check)
        }
        // The lines are the fixture's own, which a real pair of files does not have.
        if file.path == "Selected.swift" { await definition(file, in: model, check: check) }
        await restore(file, in: model, check: check)
        await reload(file, in: model, check: check)
        withExtendedLifetime(app) {}
    }

    private static func scroll(_ file: ChangedFile, in model: WorkspaceModel, size: NSSize,
                               check: (Bool, String) -> Void) async {
        let host = NSHostingView(rootView: DiffView(model: model, file: file))
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = host
        await load(window)
        guard let scroll = codeScrollView(in: host), let document = scroll.documentView else {
            check(false, "selected file has no scroll view at \(size)")
            return
        }
        let height = document.frame.height
        let bottom = height - scroll.contentView.bounds.height
        var measured: Set<CGFloat> = [height]
        check(bottom > size.height / 2, "selected file fixture is too short to scroll at \(size): \(bottom)")
        for direction in [1, -1, 1] {
            var target = direction > 0 ? 0 : bottom
            while target >= 0, target <= bottom {
                log("size=\(size) direction=\(direction) target=\(target) actual=\(scroll.contentView.bounds.minY) height=\(document.frame.height)")
                scroll.contentView.scroll(to: NSPoint(x: 0, y: target))
                scroll.reflectScrolledClipView(scroll.contentView)
                await settle(window, passes: 2)
                measured.insert(document.frame.height)
                check(abs(scroll.contentView.bounds.minY - target) < 2,
                      "scrolling to \(target) at \(size) was moved to \(scroll.contentView.bounds.minY)")
                target += CGFloat(direction) * step
            }
        }
        check(measured.count == 1, "the diff changed height while scrolling at \(size): \(measured.sorted())")
        check(!window.isVisible && !window.isKeyWindow, "selected file probe activated its window")
        window.contentView = nil
    }

    /// The row a reader left, or the one they were editing, is where the diff has to open again.
    private static func restore(_ file: ChangedFile, in model: WorkspaceModel, check: (Bool, String) -> Void) async {
        let state = SourceEditorState.file(model.editorKey(for: file.path))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 820, height: 480),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        state.showDiffRow("header-1")
        window.contentView = NSHostingView(rootView: DiffView(model: model, file: file))
        await load(window)
        guard let host = window.contentView, let scroll = codeScrollView(in: host) else {
            check(false, "restored diff has no scroll view")
            return
        }
        let opened = scroll.contentView.bounds.minY
        check(opened > 480, "a remembered row opened the diff at \(opened)")
        state.showDiffRow("header-0")
        await settle(window, passes: 30)
        check(scroll.contentView.bounds.minY < opened - 480,
              "moving the remembered row left the diff at \(scroll.contentView.bounds.minY)")
        window.contentView = nil
    }

    /// Go to Definition lands on its line whether the diff was open already or is opened by the jump.
    private static func definition(_ file: ChangedFile, in model: WorkspaceModel, check: (Bool, String) -> Void) async {
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 820, height: 480),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        let targets = [(line: 81, code: "    let added50 ="), (line: 36, code: "    let added5 ="), (line: 139, code: "let tail =")]
        for isOpen in [false, true] {
            for target in targets {
                if !isOpen { window.contentView = nil }
                await FileReview.openFromDiff(CodeLocation(path: file.path, line: target.line, column: 5), in: model, newTab: false)
                if !isOpen { window.contentView = NSHostingView(rootView: DiffView(model: model, file: file)) }
                await load(window)
                let name = "definition on line \(target.line), \(isOpen ? "diff open" : "diff opened by the jump")"
                guard let host = window.contentView, let scroll = codeScrollView(in: host) else {
                    check(false, "\(name): no scroll view")
                    continue
                }
                let visible = scroll.contentView.bounds
                guard let text = codeTexts(in: host).first(where: { $0.string.hasPrefix(target.code) }) else {
                    check(false, "\(name): not drawn as its own row, diff at \(visible.minY)")
                    continue
                }
                let row = text.convert(text.bounds, to: scroll.contentView)
                log("\(name): row=\(row.minY) visible=\(visible.minY) to \(visible.maxY)")
                check(row.minY >= visible.minY && row.minY < visible.maxY,
                      "\(name): landed at \(row.minY), outside \(visible.minY) to \(visible.maxY)")
            }
        }
        SourceEditorState.file(model.editorKey(for: file.path)).diffRequest = nil
        window.contentView = nil
    }

    /// An agent editing the file being read must not send the reader back to its first line.
    private static func reload(_ file: ChangedFile, in model: WorkspaceModel, check: (Bool, String) -> Void) async {
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 820, height: 480),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.contentView = NSHostingView(rootView: Fixture(model: model))
        await load(window)
        guard let host = window.contentView, let scroll = codeScrollView(in: host) else {
            check(false, "reloading diff has no scroll view")
            return
        }
        let state = SourceEditorState.file(model.editorKey(for: file.path))
        await wheel(scroll, by: (scroll.documentView?.frame.height ?? 0) * 0.7)
        await settle(window, passes: 30)
        let row = state.diffRow
        check(row != "header-0" && state.diffLine > 1,
              "scrolling to \(scroll.contentView.bounds.minY) was remembered as \(row ?? "nil"), line \(state.diffLine)")
        let reading = scroll.contentView.bounds.minY
        let height = scroll.documentView?.frame.height ?? 0
        do {
            let path = model.workspace.path + "/" + file.path
            let body = try String(contentsOfFile: path, encoding: .utf8)
            try (body + "// one\n// two\n// three\n").write(toFile: path, atomically: true, encoding: .utf8)
        } catch { check(false, "could not edit the selected file fixture: \(error)") }
        await model.refreshChanges()
        await settle(window, passes: 60)
        let after = codeScrollView(in: host)
        let landed = after?.contentView.bounds.minY ?? -1
        log("reload row=\(row ?? "nil") to \(state.diffRow ?? "nil") y=\(reading) to \(landed) height=\(height) to \(after?.documentView?.frame.height ?? -1)")
        check(after?.documentView?.frame.height != height, "the edited fixture did not reload")
        check(row != nil && state.diffRow == row, "a reload moved the reader from \(row ?? "nil") to \(state.diffRow ?? "nil")")
        window.contentView = nil
    }

    /// Handed to the scroll view itself: SwiftUI tracks a reader's scrolling, not a clip view that was
    /// moved, and nothing here is posted to the app or the window server.
    private static func wheel(_ scroll: NSScrollView, by distance: CGFloat) async {
        let steps = Int(distance / step)
        for index in 0..<steps {
            guard let event = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 1,
                                      wheel1: Int32(-step), wheel2: 0, wheel3: 0) else { return }
            event.setIntegerValueField(.scrollWheelEventIsContinuous, value: 1)
            let phase: CGScrollPhase = index == 0 ? .began : index == steps - 1 ? .ended : .changed
            event.setIntegerValueField(.scrollWheelEventScrollPhase, value: Int64(phase.rawValue))
            if let wheel = NSEvent(cgEvent: event) { scroll.scrollWheel(with: wheel) }
            try? await Task.sleep(for: .milliseconds(8))
        }
    }

    private struct Fixture: View {
        let model: WorkspaceModel

        var body: some View {
            if let file = model.reviewFiles.first { DiffView(model: model, file: file) }
        }
    }

    private static func codeScrollView(in view: NSView) -> NSScrollView? {
        if let scroll = view as? NSScrollView, containsCode(scroll) { return scroll }
        return view.subviews.lazy.compactMap { codeScrollView(in: $0) }.first
    }

    private static func codeTexts(in view: NSView) -> [WrappedCodeText.TextView] {
        if let text = view as? WrappedCodeText.TextView { return [text] }
        return view.subviews.flatMap { codeTexts(in: $0) }
    }

    private static func containsCode(_ view: NSView) -> Bool {
        view is WrappedCodeText.TextView || view.subviews.contains { containsCode($0) }
    }

    /// A ceiling on a diff that never loads, not a measurement of one that does.
    private static let loadPasses = 1_000

    private static func load(_ window: NSWindow) async {
        for _ in 0..<loadPasses {
            if let host = window.contentView, codeScrollView(in: host) != nil { break }
            await settle(window, passes: 1)
        }
        await settle(window, passes: 30)
    }

    private static func settle(_ window: NSWindow, passes: Int) async {
        for _ in 0..<passes {
            window.contentView?.layoutSubtreeIfNeeded()
            try? await Task.sleep(for: .milliseconds(12))
        }
    }

    private static func log(_ message: String) {
        FileHandle.standardError.write(Data((message + "\n").utf8))
    }
}
#endif
