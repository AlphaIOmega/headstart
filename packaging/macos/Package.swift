// swift-tools-version:5.10
// The Mac app's native shell. Only Apple frameworks: no Swift packages are fetched.
//   HeadstartCore  logic with no AppKit (link policy, versions, control lines, backoff, Keychain), checked by
//                  CoreChecks, which runs without XCTest (this Mac's Command Line Tools have none)
//   Headstart      the menu-bar app: window, supervisor, login item, keep awake, notifications
import PackageDescription

let package = Package(
    name: "Headstart",
    platforms: [.macOS(.v13)],
    targets: [
        .target(name: "HeadstartCore", path: "Sources/HeadstartCore",
                linkerSettings: [.linkedFramework("Security")]),
        .executableTarget(name: "Headstart", dependencies: ["HeadstartCore"], path: "Sources/Headstart",
                          linkerSettings: [.linkedFramework("AppKit"), .linkedFramework("WebKit"),
                                           .linkedFramework("ServiceManagement"), .linkedFramework("IOKit"),
                                           .linkedFramework("UserNotifications")]),
        .executableTarget(name: "CoreChecks", dependencies: ["HeadstartCore"], path: "Sources/CoreChecks"),
    ],
    swiftLanguageVersions: [.v5]
)
