import AppKit

final class Launcher: NSObject, NSApplicationDelegate {
    let child = Process()
    let commands = Pipe()
    let events = Pipe()
    var ready = false
    var quitting = false
    var finished = false
    var conflict = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        let menu = NSMenu()
        let main = NSMenu()
        let root = NSMenuItem()
        root.submenu = menu
        main.addItem(root)
        NSApp.mainMenu = main
        for (title, path, key) in [("Open Archive", "/", "o"), ("Processing", "/processing", "p"),
                                    ("Settings…", "/settings", ","), ("Help", "/help", "?")] {
            let item = menu.addItem(withTitle: title, action: #selector(showPage(_:)), keyEquivalent: key)
            item.target = self
            item.representedObject = path
        }
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit File Archive Research Tool",
                     action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        let bundle = Bundle.main
        if let python = bundle.object(forInfoDictionaryKey: "DevelopmentPython") as? String,
           let script = bundle.object(forInfoDictionaryKey: "DevelopmentHelper") as? String {
            child.executableURL = URL(fileURLWithPath: python)
            child.arguments = ["-B", script]
        } else if let resources = bundle.resourceURL {
            child.executableURL = resources.appendingPathComponent("Runtime/bin/python3.13")
            child.arguments = ["-I", "-B", "-S", resources.appendingPathComponent("app/launcher.py").path]
            child.currentDirectoryURL = resources
        } else {
            fail("Missing application resources.", "Reinstall File Archive Research Tool.")
            return
        }
        var env = ProcessInfo.processInfo.environment
        for key in ["PYTHONPATH", "PYTHONHOME", "FART_DATABASE", "FART_PAUSED_BATCH"] {
            env.removeValue(forKey: key)
        }
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        child.environment = env
        child.standardInput = commands
        child.standardOutput = events
        signal(SIGPIPE, SIG_IGN)
        do {
            try child.run()
        } catch {
            fail("Could not start the archive server.", error.localizedDescription)
            return
        }
        DispatchQueue.global().async { [self] in
            var buffer = Data()
            while true {
                let data = events.fileHandleForReading.availableData
                if data.isEmpty { break }
                buffer.append(data)
                while let newline = buffer.firstIndex(of: 10) {
                    let message = String(decoding: buffer[..<newline], as: UTF8.self)
                    buffer.removeSubrange(...newline)
                    DispatchQueue.main.async { self.receive(message) }
                }
            }
            child.waitUntilExit()
            DispatchQueue.main.async { self.exited() }
        }
    }

    func receive(_ message: String) {
        switch message {
        case "READY":
            ready = true
            if !quitting { open("/") }
        case "CONFLICT": conflict = true
        case "WORKING", "REQUEST":
            quitting = false
            alert("The archive is still open.", message == "WORKING"
                  ? "Let exports and active jobs finish. You can pause the queue in Processing and quit after the current job finishes."
                  : "A request is still in progress. Try Quit again when it finishes.")
        default: break
        }
    }

    func exited() {
        finished = true
        if conflict {
            fail("Port 8766 is already in use.", "Another archive server or application is running. Close it when safe, then reopen this app. The other process was left running.")
        } else if quitting && child.terminationStatus == 0 {
            NSApp.terminate(nil)
        } else {
            fail("The archive server stopped.", "Check that the application and its dependencies are available, then reopen it.")
        }
    }

    func alert(_ title: String, _ text: String) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        alert.runModal()
    }

    func fail(_ title: String, _ text: String) {
        finished = true
        alert(title, text)
        NSApp.terminate(nil)
    }

    func open(_ path: String) {
        guard ready, !quitting, child.isRunning else { return }
        let url = URL(string: "http://127.0.0.1:8766" + path)!
        if !NSWorkspace.shared.open(url) {
            alert("Open the archive in your browser", url.absoluteString)
        }
    }

    @objc func showPage(_ sender: NSMenuItem) {
        if let path = sender.representedObject as? String { open(path) }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        open("/")
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if finished { return .terminateNow }
        if !quitting {
            quitting = true
            try? commands.fileHandleForWriting.write(contentsOf: Data("QUIT\n".utf8))
        }
        return .terminateCancel
    }
}

let app = NSApplication.shared
let launcher = Launcher()
app.delegate = launcher
app.setActivationPolicy(.regular)
app.run()
