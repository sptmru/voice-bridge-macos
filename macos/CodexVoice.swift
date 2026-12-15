import AppKit
import AVFoundation

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let statusLine = NSMenuItem(title: "Stopped", action: nil, keyEquivalent: "")
    private let micLine = NSMenuItem(title: "Microphone inactive", action: nil, keyEquivalent: "")
    private let errorLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private let devicesMenu = NSMenu()
    private var microphoneItem: NSMenuItem!
    private var input: FileHandle?
    private var worker: Process?
    private var workerOutput = Data()
    private var polling = false
    private var exiting = false
    private var configuredDevice = "default"
    private var timer: Timer?
    private var listeners: [NSObjectProtocol] = []

    private var resources: URL { Bundle.main.resourceURL! }

    func applicationDidFinishLaunching(_ notification: Notification) {
        signal(SIGPIPE, SIG_IGN)
        menu.delegate = self
        menu.addItem(statusLine)
        menu.addItem(micLine)
        menu.addItem(errorLine)
        errorLine.isHidden = true
        menu.addItem(.separator())
        add("Start microphone bridge", #selector(startMic))
        add("Start duplex bridge", #selector(startDuplex))
        add("Stop bridge", #selector(stop))
        microphoneItem = NSMenuItem(title: "Microphone", action: nil, keyEquivalent: "")
        microphoneItem.submenu = devicesMenu
        menu.addItem(microphoneItem)
        menu.addItem(.separator())
        add("Open logs", #selector(openLogs))
        add("Run diagnostics…", #selector(doctor))
        menu.addItem(.separator())
        add("Quit Codex Voice", #selector(quitApp))
        statusItem.menu = menu
        updateIcon("Stopped", transmitting: false)
        let center = NSWorkspace.shared.notificationCenter
        for (event, line) in [(NSWorkspace.willSleepNotification, "sleep"), (NSWorkspace.didWakeNotification, "wake")] {
            listeners.append(center.addObserver(forName: event, object: nil, queue: .main) { [weak self] _ in
                self?.write(line)
            })
        }
        startWorker()
        timer = Timer.scheduledTimer(withTimeInterval: 1.25, repeats: true) { [weak self] _ in
            self?.refresh()
        }
        refresh()
    }

    private func add(_ title: String, _ selector: Selector) {
        let item = NSMenuItem(title: title, action: selector, keyEquivalent: "")
        item.target = self
        menu.addItem(item)
    }

    private func startWorker() {
        let process = Process()
        let incoming = Pipe()
        let outgoing = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-B", resources.appendingPathComponent("voice.py").path, "_service"]
        process.standardInput = incoming
        process.standardOutput = outgoing
        process.standardError = FileHandle.nullDevice
        outgoing.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty else {
                handle.readabilityHandler = nil
                return
            }
            DispatchQueue.main.async { self?.receive(data) }
        }
        process.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                guard let self else { return }
                self.input = nil
                self.worker = nil
                if self.exiting {
                    NSApp.reply(toApplicationShouldTerminate: true)
                } else {
                    self.showWorkerError("Audio service exited. Quit and reopen Codex Voice.")
                }
            }
        }
        do {
            try process.run()
            worker = process
            input = incoming.fileHandleForWriting
        } catch {
            showWorkerError(error.localizedDescription)
        }
    }

    private func showWorkerError(_ message: String) {
        statusLine.title = "Error"
        micLine.title = "Microphone inactive"
        errorLine.title = message
        errorLine.isHidden = false
        updateIcon("Error", transmitting: false)
    }

    private func write(_ message: String) {
        try? input?.write(contentsOf: Data((message + "\n").utf8))
    }

    private func receive(_ data: Data) {
        workerOutput.append(data)
        while let end = workerOutput.firstIndex(of: 10) {
            let line = String(decoding: workerOutput[..<end], as: UTF8.self)
            workerOutput.removeSubrange(...end)
            let fields = line.split(separator: " ")
            guard fields.count == 3, fields[0] == "auth" else { continue }
            let serial = String(fields[1])
            let state = AVCaptureDevice.authorizationStatus(for: .audio)
            if state == .notDetermined && fields[2] == "request" {
                NSApp.activate(ignoringOtherApps: true)
                AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                    DispatchQueue.main.async { self?.write("auth \(serial) \(granted ? "authorized" : "denied")") }
                }
            } else {
                let description: String
                switch state {
                case .authorized: description = "authorized"
                case .restricted: description = "restricted"
                case .denied: description = "denied"
                case .notDetermined: description = "not determined"
                @unknown default: description = "unknown"
                }
                write("auth \(serial) \(description)")
            }
        }
    }

    private func cli(_ arguments: [String], completion: @escaping (Int32, Data) -> Void) {
        DispatchQueue.global(qos: .userInitiated).async { [resources] in
            let process = Process()
            let output = Pipe()
            process.executableURL = resources.appendingPathComponent("codex-voice")
            process.arguments = arguments
            process.standardInput = FileHandle.nullDevice
            process.standardOutput = output
            process.standardError = output
            let result: (Int32, Data)
            do {
                try process.run()
                let data = output.fileHandleForReading.readDataToEndOfFile()
                process.waitUntilExit()
                result = (process.terminationStatus, data)
            } catch {
                result = (1, Data(error.localizedDescription.utf8))
            }
            DispatchQueue.main.async { completion(result.0, result.1) }
        }
    }

    private func refresh() {
        guard !polling, worker != nil else { return }
        polling = true
        cli(["status", "--json"]) { [weak self] code, data in
            guard let self else { return }
            self.polling = false
            guard self.worker != nil, code == 0,
                  let status = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
            let state = status["state"] as? String ?? "Stopped"
            let host = status["sshHost"] as? String ?? ""
            let mic = status["microphone"] as? [String: Any]
            let transmitting = mic?["transferring"] as? Bool ?? false
            let device = status["resolvedMicrophone"] as? String ?? status["audioDevice"] as? String ?? "default"
            self.configuredDevice = status["configuredDevice"] as? String ?? device
            self.statusLine.title = host.isEmpty ? state : "\(state) · \(host)"
            self.micLine.title = transmitting ? "Microphone transmitting · \(device)" : "Microphone inactive"
            let error = status["lastError"] as? String
            self.errorLine.title = error.map { String($0.prefix(100)) } ?? ""
            self.errorLine.isHidden = error == nil
            self.updateIcon(state, transmitting: transmitting)
        }
    }

    private func updateIcon(_ state: String, transmitting: Bool) {
        let icons = [
            "Stopped": "mic.slash", "Connecting": "mic.badge.plus", "Streaming": "mic.fill",
            "Reconnecting": "arrow.clockwise", "Error": "exclamationmark.triangle.fill"
        ]
        let accessibility = "Codex Voice: \(state). Microphone \(transmitting ? "transmitting" : "inactive")."
        statusItem.button?.image = NSImage(systemSymbolName: icons[state] ?? "mic.slash", accessibilityDescription: accessibility)
            ?? NSImage(systemSymbolName: "mic", accessibilityDescription: accessibility)
        statusItem.button?.contentTintColor = transmitting ? .systemRed : nil
        statusItem.button?.toolTip = accessibility
        statusItem.button?.setAccessibilityLabel(accessibility)
    }

    func menuWillOpen(_ menu: NSMenu) {
        refresh()
        devicesMenu.removeAllItems()
        addDevice("System default", selection: "default", selected: configuredDevice == "default")
        cli(["devices", "--json"]) { [weak self] code, data in
            guard let self, code == 0,
                  let devices = (try? JSONSerialization.jsonObject(with: data)) as? [[String: String]] else { return }
            self.devicesMenu.removeAllItems()
            self.addDevice("System default", selection: "default", selected: self.configuredDevice == "default")
            for device in devices {
                guard let name = device["name"], let index = device["index"] else { continue }
                let unique = devices.filter { $0["name"] == name }.count == 1 && !name.contains(":")
                self.addDevice(unique ? name : "\(name) [\(index)]", selection: unique ? name : index,
                               selected: [name, index].contains(self.configuredDevice))
            }
        }
    }

    private func addDevice(_ title: String, selection: String, selected: Bool) {
        let item = NSMenuItem(title: title, action: #selector(selectDevice(_:)), keyEquivalent: "")
        item.target = self
        item.representedObject = selection
        item.state = selected ? .on : .off
        devicesMenu.addItem(item)
    }

    @objc private func selectDevice(_ item: NSMenuItem) {
        if let device = item.representedObject as? String { perform(["devices", "--select", device]) }
    }
    @objc private func startMic() { start(["--mic-only"]) }
    @objc private func startDuplex() { start(["--duplex"]) }
    private func start(_ arguments: [String]) {
        cli(["status", "--json"]) { [weak self] _, data in
            let status = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            let enabled = status?["enabled"] as? Bool ?? false
            let duplex = status?["duplex"] as? Bool ?? false
            let switching = duplex != arguments.contains("--duplex")
            let error = status?["state"] as? String == "Error"
            self?.perform([enabled && (switching || error) ? "restart" : "start"] + arguments)
        }
    }
    @objc private func stop() { perform(["stop"]) }
    @objc private func quitApp() { NSApp.terminate(nil) }
    @objc private func openLogs() {
        cli(["logs", "--path"]) { [weak self] code, data in
            let path = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .newlines)
            guard code == 0, FileManager.default.fileExists(atPath: path) else {
                self?.showReport("Logs", "The log will appear after the audio service starts.")
                return
            }
            NSWorkspace.shared.open(URL(fileURLWithPath: path))
        }
    }
    @objc private func doctor() {
        cli(["doctor"]) { [weak self] _, data in
            self?.showReport("Codex Voice diagnostics", String(decoding: data, as: UTF8.self))
        }
    }

    private func perform(_ args: [String]) {
        cli(args) { [weak self] code, data in
            self?.refresh()
            if code != 0 { self?.showReport("Codex Voice", String(decoding: data, as: UTF8.self)) }
        }
    }

    private func showReport(_ title: String, _ message: String) {
        let alert = NSAlert()
        alert.messageText = title
        let view = NSTextView(frame: NSRect(x: 0, y: 0, width: 560, height: 280))
        view.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        view.string = message
        view.isEditable = false
        let scroll = NSScrollView(frame: view.frame)
        scroll.documentView = view
        scroll.hasVerticalScroller = true
        alert.accessoryView = scroll
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard worker?.isRunning == true else { return .terminateNow }
        if !exiting {
            exiting = true
            timer?.invalidate()
            write("quit")
        }
        return .terminateLater
    }
}

let application = NSApplication.shared
let delegate = AppDelegate()
application.delegate = delegate
application.setActivationPolicy(.accessory)
application.run()
