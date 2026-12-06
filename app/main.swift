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
    var freeAtStart: Int64?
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
            b.contentTintColor = f < 50_000_000_000 ? .systemRed : (f < 100_000_000_000 ? .systemOrange : nil)
            b.toolTip = f < 50_000_000_000 ? "Low disk space: below 50 GB free" :
                (f < 100_000_000_000 ? "Disk space warning: below 100 GB free" : "Disk Cleanup")
        }
    }

    func menuNeedsUpdate(_ m: NSMenu) {
        m.removeAllItems()
        if let f = freeBytes(), let t = totalBytes() {
            m.addItem(disabled("Free: \(gb(f)) of \(gb(t))"))
            if f < 50_000_000_000 { m.addItem(disabled("Low disk space: below 50 GB free")) }
            else if f < 100_000_000_000 { m.addItem(disabled("Disk space warning: below 100 GB free")) }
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
            m.addItem(action("Clear recent Go/lint caches…", #selector(clearRecentCaches)))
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
        Removes Go and lint cache entries no build has used for a few hours (builds just redo \
        those pieces), old download-cache files, and worktrees that no open chat or program uses, \
        that are clean, idle for a day and have every commit on a remote. Each worktree is backed \
        up first. Runs the commands in your settings.

        Chat history, databases, Docker volumes, simulator data and agent workspaces are kept.

        Review the report for removed, skipped or failed items. Takes a few minutes.
        """
        a.addButton(withTitle: "Clean up")
        a.addButton(withTitle: "Cancel")
        NSApp.activate(ignoringOtherApps: true)
        if a.runModal() == .alertFirstButtonReturn { run(apply: true) }
    }

    @objc func clearRecentCaches() {
        let a = NSAlert()
        a.alertStyle = .warning
        a.messageText = "Are builds and their launchers paused?"
        a.informativeText = """
        Clear recent Go and golangci-lint cache entries only after all Go/lint build and test jobs, \
        plus every agent, scheduler and other launcher that could start them, are paused. \
        Keep them paused until cleanup finishes or stops. This app does not pause jobs for you.

        Eligible old download-cache files may also be cleaned. Source worktrees, chat history, \
        databases, Docker volumes, simulator device data and agent workspaces are preserved. \
        Later builds and lint checks may need a full rebuild of their caches.

        Current activity checks can still refuse cleanup. Choose Cancel if the paused window is uncertain.
        """
        a.addButton(withTitle: "Builds paused — clear caches")
        a.addButton(withTitle: "Cancel")
        a.buttons.last?.keyEquivalent = "\u{1b}"
        NSApp.activate(ignoringOtherApps: true)
        if a.runModal() == .alertFirstButtonReturn { run(apply: true, idleCaches: true) }
    }

    func run(apply: Bool, idleCaches: Bool = false) {
        guard proc == nil else { return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = [script.path] + (apply ? ["--apply"] : []) +
            (apply && idleCaches ? ["--idle-caches", "--builds-paused"] : [])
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
        freeAtStart = freeBytes()
        lastLine = ""
        do { try p.run(); proc = p } catch { notify("Disk Cleanup could not start", error.localizedDescription) }
        refreshTitle()
    }

    func finished(status: Int32, apply: Bool) {
        proc = nil
        refreshTitle()
        let summary = summaryLine()
        let observed = observedSpaceChange()
        switch status {
        case 0: notify(apply ? "Cache cleanup finished" : "Preview ready", apply ? observed : summary)
        case 3: notify("Disk Cleanup", "Another clean-up is already running.")
        case 15, 130: notify("Disk Cleanup stopped", "Some cleanup may already have completed. See the report and action journal.")
        default: notify("Disk Cleanup had a problem", "Some steps may have completed. Exit \(status). See the report and action journal.")
        }
        if status != 3 && FileManager.default.fileExists(atPath: lastLog.path) { showLast() }
    }

    func observedSpaceChange() -> String {
        guard let start = freeAtStart, let end = freeBytes() else { return "See the report for cleanup results." }
        let delta = Double(end - start) / 1_000_000_000
        let change = String(format: "%.2f GB", abs(delta))
        return "Observed free space \(delta >= 0 ? "increased" : "decreased") by \(change). Other apps may also be writing. See the report for results."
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
