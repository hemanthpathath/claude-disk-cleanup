// Disk Cleanup: a menu bar app that frees disk space Claude-driven building and testing leaves behind.
// Runs the bundled disk_cleanup.py on demand. Shows free space; Preview changes nothing, Clean up asks first.
import AppKit

let home = FileManager.default.homeDirectoryForCurrentUser
let script = Bundle.main.url(forResource: "disk_cleanup", withExtension: "py")!
let python = FileManager.default.isExecutableFile(atPath: "/usr/bin/python3") ? "/usr/bin/python3" : "/opt/homebrew/bin/python3"
let logsDir = home.appendingPathComponent("Library/Logs/DiskCleanup")
let lastLog = logsDir.appendingPathComponent("last.log")
let configFile = home.appendingPathComponent(".config/disk-cleanup/config.ini")

func freeBytes() -> Int64? {
    (try? home.resourceValues(forKeys: [.volumeAvailableCapacityKey]))?.volumeAvailableCapacity.map(Int64.init)
}
func totalBytes() -> Int64? {
    (try? home.resourceValues(forKeys: [.volumeTotalCapacityKey]))?.volumeTotalCapacity.map(Int64.init)
}
func gb(_ b: Int64) -> String { String(format: "%.0f GB", Double(b) / 1_000_000_000) }

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let menu = NSMenu()
    var proc: Process?
    var mode = ""
    var started = Date()
    var lastLine = ""
    var timer: Timer?

    func applicationDidFinishLaunching(_ n: Notification) {
        // one copy only: opening the app while it already runs just leaves the running one
        let me = ProcessInfo.processInfo.processIdentifier
        if NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
            .contains(where: { $0.processIdentifier != me }) {
            NSApp.terminate(nil)
            return
        }
        item.autosaveName = "local.disk-cleanup.status"  // macOS keeps the position the user drags it to
        menu.delegate = self
        item.menu = menu
        refreshTitle()
        timer = Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { [weak self] _ in self?.refreshTitle() }
    }

    func refreshTitle() {
        guard let b = item.button else { return }
        let running = proc != nil
        b.image = NSImage(systemSymbolName: running ? "arrow.triangle.2.circlepath" : "internaldrive",
                          accessibilityDescription: "Disk Cleanup")
        b.imagePosition = .imageLeading
        if let f = freeBytes() {
            b.title = " " + String(format: "%.0fG", Double(f) / 1_000_000_000)
            // warn colour below 50 GB
            b.contentTintColor = f < 50_000_000_000 ? .systemRed : nil
        }
    }

    func menuNeedsUpdate(_ m: NSMenu) {
        m.removeAllItems()
        if let f = freeBytes(), let t = totalBytes() {
            m.addItem(disabled("Free: \(gb(f)) of \(gb(t))"))
        }
        if proc != nil {
            let mins = Int(Date().timeIntervalSince(started) / 60)
            m.addItem(disabled("\(mode == "apply" ? "Cleaning up" : "Previewing")… (\(mins) min)"))
            if !lastLine.isEmpty { m.addItem(disabled("  " + String(lastLine.prefix(70)))) }
            m.addItem(.separator())
            m.addItem(action("Stop", #selector(stop)))
        } else {
            m.addItem(.separator())
            m.addItem(action("Preview cleanup (changes nothing)", #selector(preview)))
            m.addItem(action("Clean up now…", #selector(apply)))
        }
        m.addItem(.separator())
        let last = action("Show last report", #selector(showLast))
        last.isEnabled = FileManager.default.fileExists(atPath: lastLog.path)
        m.addItem(last)
        m.addItem(action("Open logs folder", #selector(openLogs)))
        m.addItem(action("Open settings…", #selector(openSettings)))
        m.addItem(.separator())
        m.addItem(action("Quit Disk Cleanup", #selector(quit)))
    }

    func disabled(_ t: String) -> NSMenuItem { let i = NSMenuItem(title: t, action: nil, keyEquivalent: ""); i.isEnabled = false; return i }
    func action(_ t: String, _ s: Selector) -> NSMenuItem { let i = NSMenuItem(title: t, action: s, keyEquivalent: ""); i.target = self; return i }

    @objc func preview() { run(apply: false) }

    @objc func apply() {
        let a = NSAlert()
        a.messageText = "Clean up now?"
        a.informativeText = """
        Removes worktrees that are clean, have every commit on a remote and were unused for a day \
        (a backup ref and their small ignored files such as .env are saved first); unused build \
        caches; Docker leftovers of deleted folders; finished agent run workspaces.

        Never touches: chat transcripts, any folder an open Claude chat or a running program uses, \
        anything with uncommitted or unpushed work, folders protected in settings.

        Builds may be slower for a while afterwards. Takes a few minutes.
        """
        a.addButton(withTitle: "Clean up")
        a.addButton(withTitle: "Cancel")
        NSApp.activate(ignoringOtherApps: true)
        if a.runModal() == .alertFirstButtonReturn { run(apply: true) }
    }

    func run(apply: Bool) {
        guard proc == nil else { return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = [script.path] + (apply ? ["--apply"] : [])
        p.currentDirectoryURL = home
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] h in
            let d = h.availableData
            guard !d.isEmpty, let s = String(data: d, encoding: .utf8) else { return }
            let line = s.split(separator: "\n").last.map(String.init)?.trimmingCharacters(in: .whitespaces) ?? ""
            if !line.isEmpty { DispatchQueue.main.async { self?.lastLine = line } }
        }
        p.terminationHandler = { [weak self] t in
            pipe.fileHandleForReading.readabilityHandler = nil
            DispatchQueue.main.async { self?.finished(status: t.terminationStatus, apply: apply) }
        }
        mode = apply ? "apply" : "preview"
        started = Date()
        lastLine = ""
        do { try p.run(); proc = p } catch { notify("Disk Cleanup could not start", error.localizedDescription) }
        refreshTitle()
    }

    func finished(status: Int32, apply: Bool) {
        proc = nil
        refreshTitle()
        let summary = summaryLine()
        switch status {
        case 0: notify(apply ? "Clean-up finished" : "Preview ready", summary)
        case 3: notify("Disk Cleanup", "Another clean-up is already running.")
        case 15, 130: notify("Disk Cleanup stopped", "Stopped before it finished. Nothing was left half-removed.")
        default: notify("Disk Cleanup had a problem", "Exit \(status). See the last report.")
        }
        if status == 0 { showLast() }
    }

    func summaryLine() -> String {
        guard let s = try? String(contentsOf: lastLog, encoding: .utf8) else { return "" }
        return s.split(separator: "\n").map(String.init)
            .last(where: { $0.hasPrefix("Done.") || $0.hasPrefix("Preview done.") }) ?? ""
    }

    @objc func stop() { proc?.terminate() }   // SIGTERM: the script's trap releases its locks
    @objc func showLast() {
        let te = URL(fileURLWithPath: "/System/Applications/TextEdit.app")
        NSWorkspace.shared.open([lastLog.resolvingSymlinksInPath()], withApplicationAt: te, configuration: NSWorkspace.OpenConfiguration())
    }
    @objc func openLogs() {
        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
        NSWorkspace.shared.open(logsDir)
    }
    @objc func openSettings() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = [script.path, "--init-config"]
        p.standardOutput = FileHandle.nullDevice
        try? p.run(); p.waitUntilExit()
        let te = URL(fileURLWithPath: "/System/Applications/TextEdit.app")
        NSWorkspace.shared.open([configFile], withApplicationAt: te, configuration: NSWorkspace.OpenConfiguration())
    }
    @objc func quit() { proc?.terminate(); NSApp.terminate(nil) }

    func notify(_ title: String, _ body: String) {
        func esc(_ s: String) -> String { s.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"") }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        p.arguments = ["-e", "display notification \"\(esc(body))\" with title \"\(esc(title))\""]
        try? p.run()
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
