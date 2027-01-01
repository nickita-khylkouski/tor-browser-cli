import AppKit
import AVFoundation
import CoreMedia
import Foundation
import ScreenCaptureKit

final class RecordingEvents: NSObject, SCRecordingOutputDelegate {
    func recordingOutputDidStartRecording(_ output: SCRecordingOutput) { "recording started".printed() }
    func recordingOutput(_ output: SCRecordingOutput, didFailWithError error: any Error) {
        fputs("recording failed: \(error)\n", stderr)
    }
    func recordingOutputDidFinishRecording(_ output: SCRecordingOutput) { "recording finished".printed() }
}

extension String {
    func printed() { Swift.print(self); fflush(stdout) }
}

struct Capture {
    let stream: SCStream
    let output: SCRecordingOutput
    var windowID: CGWindowID
}

@main struct WindowRecorder {
    static func find(_ windows: [SCWindow], owner: String) -> SCWindow? {
        let candidates = windows.filter { $0.owningApplication?.applicationName == owner && $0.frame.width >= 400 }
        if owner == "Terminal" {
            return candidates.first { ($0.title ?? "").contains("π") }
        }
        return candidates.first { $0.isOnScreen && !($0.title ?? "").isEmpty }
            ?? candidates.first { !($0.title ?? "").isEmpty }
    }

    static func make(_ window: SCWindow, path: String, delegate: RecordingEvents) async throws -> Capture {
        let configuration = SCStreamConfiguration()
        configuration.width = 1280
        configuration.height = 900
        configuration.minimumFrameInterval = CMTime(value: 1, timescale: 60)
        configuration.queueDepth = 5
        configuration.showsCursor = true
        configuration.scalesToFit = true
        let stream = SCStream(filter: SCContentFilter(desktopIndependentWindow: window),
                              configuration: configuration, delegate: nil)
        let recordingConfig = SCRecordingOutputConfiguration()
        recordingConfig.outputURL = URL(fileURLWithPath: path)
        recordingConfig.outputFileType = .mov
        let output = SCRecordingOutput(configuration: recordingConfig, delegate: delegate)
        try stream.addRecordingOutput(output)
        try await stream.startCapture()
        return Capture(stream: stream, output: output, windowID: window.windowID)
    }

    static func main() async throws {
        _ = NSApplication.shared
        guard CommandLine.arguments.count >= 3 else {
            fputs("usage: record_windows_native tor.mov terminal.mov [seconds]\n", stderr)
            exit(2)
        }
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        guard let torWindow = find(content.windows, owner: "Tor Browser"),
              let terminalWindow = find(content.windows, owner: "Terminal") else {
            throw NSError(domain: "WindowRecorder", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "Both Tor Browser and Pi Terminal must be open"])
        }
        let delegate = RecordingEvents()
        var tor = try await make(torWindow, path: CommandLine.arguments[1], delegate: delegate)
        let terminal = try await make(terminalWindow, path: CommandLine.arguments[2], delegate: delegate)
        "capturing Tor \(tor.windowID) and Pi Terminal \(terminal.windowID) at up to 60 fps".printed()

        var stopped = false
        signal(SIGINT, SIG_IGN)
        signal(SIGTERM, SIG_IGN)
        let sigint = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        let sigterm = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        sigint.setEventHandler { stopped = true }
        sigterm.setEventHandler { stopped = true }
        sigint.resume(); sigterm.resume()
        let limit = CommandLine.arguments.count > 3 ? Double(CommandLine.arguments[3]) : nil
        let start = Date()
        while !stopped && (limit == nil || Date().timeIntervalSince(start) < limit!) {
            try await Task.sleep(for: .seconds(1))
            let latest = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            if let window = find(latest.windows, owner: "Tor Browser"), window.windowID != tor.windowID {
                try await tor.stream.updateContentFilter(SCContentFilter(desktopIndependentWindow: window))
                tor.windowID = window.windowID
                "switched Tor capture to window \(tor.windowID)".printed()
            }
        }
        try await tor.stream.stopCapture()
        try await terminal.stream.stopCapture()
        try tor.stream.removeRecordingOutput(tor.output)
        try terminal.stream.removeRecordingOutput(terminal.output)
        try await Task.sleep(for: .milliseconds(500))
        "capture complete".printed()
    }
}
