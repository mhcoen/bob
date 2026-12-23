// cgwindowid - Get the CGWindowNumber for a named app's window.
// Usage: cgwindowid "AppName" ["WindowTitle"]
// Prints the numeric window ID to stdout, exits 1 if not found.

import AppKit
import CoreGraphics
import Foundation

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: cgwindowid AppName [WindowTitle]\n", stderr)
    exit(1)
}

let args = CommandLine.arguments
let identity = args[1] == "--identity"
if identity && args.count != 5 { exit(1) }
let appName = args[identity ? 2 : 1]
let windowTitle = !identity && args.count >= 3 ? args[2] : nil
var matches = [String]()

let opts = CGWindowListOption(
    arrayLiteral: .optionOnScreenOnly, .excludeDesktopElements
)
guard let windows = CGWindowListCopyWindowInfo(opts, kCGNullWindowID)
    as? [[String: Any]] else {
    fputs("Error: Cannot query window list\n", stderr)
    exit(1)
}

for win in windows {
    guard let owner = win[kCGWindowOwnerName as String] as? String,
          owner == appName else { continue }

    if let title = windowTitle {
        let winTitle = win[kCGWindowName as String] as? String ?? ""
        if winTitle != title { continue }
    }

    guard let winID = win[kCGWindowNumber as String] as? Int else { continue }
    if !identity {
        print(winID)
        exit(0)
    }
    guard win[kCGWindowLayer as String] as? Int == 0,
          let pid = win[kCGWindowOwnerPID as String] as? Int32 else { continue }
    if !args[3].isEmpty {
        guard String(pid) == args[3],
              let app = NSRunningApplication(processIdentifier: pid),
              let binary = app.executableURL,
              binary.resolvingSymlinksInPath().path ==
                URL(fileURLWithPath: args[4]).resolvingSymlinksInPath().path else { continue }
    }
    matches.append("\(pid):\(winID)")
}
guard matches.count == 1 else { exit(1) }
print(matches[0])
