import AppKit
import Foundation
import IOKit.pwr_mgt
import ServiceManagement
import UserNotifications

/// Keep the Mac from sleeping while Headstart watches job boards. A PreventSystemSleep assertion is honoured
/// by macOS only on mains power, so this is automatically "only while plugged in". The display may still sleep.
final class KeepAwake {
    private var assertion: IOPMAssertionID = 0
    private(set) var held = false

    func set(_ on: Bool) {
        if on && !held {
            let r = IOPMAssertionCreateWithName(kIOPMAssertionTypePreventSystemSleep as CFString,
                                                IOPMAssertionLevel(kIOPMAssertionLevelOn),
                                                "Headstart is watching job boards" as CFString, &assertion)
            held = (r == kIOReturnSuccess)
            Log.info(held ? "keep awake: on (applies while plugged in)" : "keep awake: macOS refused (\(r))")
        } else if !on && held {
            IOPMAssertionRelease(assertion)
            held = false
            Log.info("keep awake: off")
        }
    }
}

/// Start at login through SMAppService (System Settings → General → Login Items).
enum LoginItem {
    static var service: SMAppService { .mainApp }
    static var isOn: Bool { service.status == .enabled }
    static var needsApproval: Bool { service.status == .requiresApproval }

    /// Turn it on or off. Returns a problem to show, or nil.
    @discardableResult
    static func set(_ on: Bool) -> String? {
        do {
            if on { try service.register() } else { try service.unregister() }
            Log.info("start at login: \(on ? "on" : "off") (status \(service.status.rawValue))")
            if on && needsApproval {
                return "macOS needs your OK: in System Settings → General → Login Items, switch Headstart on."
            }
            return nil
        } catch {
            Log.warn("start at login: \(error.localizedDescription)")
            if on && needsApproval {
                return "macOS needs your OK: in System Settings → General → Login Items, switch Headstart on."
            }
            return error.localizedDescription
        }
    }

    static func openSettings() { SMAppService.openSystemSettingsLoginItems() }
}

/// Mac notifications. Optional: if the person declines, everything still shows in the menu and window.
final class Notifier: NSObject, UNUserNotificationCenterDelegate {
    var onClick: () -> Void = {}
    private var asked = false
    private var allowed = false

    override init() {
        super.init()
        UNUserNotificationCenter.current().delegate = self
    }

    func post(_ title: String, _ body: String) {
        let center = UNUserNotificationCenter.current()
        let send = {
            let c = UNMutableNotificationContent()
            c.title = title
            c.body = body
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: c, trigger: nil)) { e in
                if let e { Log.info("notification not shown: \(e.localizedDescription)") }
            }
        }
        if allowed { return send() }
        center.requestAuthorization(options: [.alert, .sound]) { ok, err in
            DispatchQueue.main.async {
                self.asked = true
                self.allowed = ok
                if ok { send() } else if let err { Log.info("notifications unavailable: \(err.localizedDescription)") }
            }
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        DispatchQueue.main.async { self.onClick() }
        done()
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        done([.banner])
    }
}

/// One Headstart per Mac account: an exclusive lock on data/app.lock, held until the app exits.
enum SingleInstance {
    private static var fd: Int32 = -1
    static let showNotice = Notification.Name("io.github.alphaiomega.headstart.show")

    /// True if this process holds the lock (it is the only Headstart running for this data folder).
    static func acquire() -> Bool {
        fd = open(AppPaths.lockFile.path, O_RDWR | O_CREAT | O_CLOEXEC, 0o600)
        guard fd >= 0 else { return true }             // cannot lock: better to run than to refuse
        return flock(fd, LOCK_EX | LOCK_NB) == 0
    }

    /// Ask the running copy to show its window, then bring it forward.
    static func handOff() {
        DistributedNotificationCenter.default().postNotificationName(showNotice, object: nil, userInfo: nil,
                                                                     deliverImmediately: true)
        let me = ProcessInfo.processInfo.processIdentifier
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: AppPaths.bundleID)
            where app.processIdentifier != me {
            app.activate()
        }
    }
}

/// True when an Intel build runs under Rosetta on an Apple silicon Mac.
func runningUnderRosetta() -> Bool {
    var translated: Int32 = 0
    var size = MemoryLayout<Int32>.size
    return sysctlbyname("sysctl.proc_translated", &translated, &size, nil, 0) == 0 && translated == 1
}

/// Was this launch the login item starting Headstart (so it should stay in the menu bar, window closed)?
func launchedAtLogin() -> Bool {
    guard let event = NSAppleEventManager.shared().currentAppleEvent else { return false }
    return event.eventID == kAEOpenApplication &&
        event.paramDescriptor(forKeyword: keyAEPropData)?.enumCodeValue == keyAELaunchedAsLogInItem
}
