import AppKit

// Headstart's menu-bar app. See docs/mac-app-design.md.
let app = NSApplication.shared
let controller = AppController()
app.delegate = controller
app.run()
