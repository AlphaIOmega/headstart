// Checks for HeadstartCore. Runs without XCTest:  swift run CoreChecks [--keychain]
// Exit status 0 when every check passes. --keychain also round-trips a throwaway login-Keychain item
// (service "Headstart core check <random>"), deleted at the end.
import Foundation
import HeadstartCore

var failures = 0
var passed = 0

func check(_ ok: @autoclosure () -> Bool, _ name: String, file: StaticString = #file, line: UInt = #line) {
    if ok() {
        passed += 1
    } else {
        failures += 1
        print("FAIL \(name)  (line \(line))")
    }
}

// ---- link policy -----------------------------------------------------------------------------------------

func decide(_ s: String, _ port: Int? = 8766) -> LinkDecision {
    guard let u = URL(string: s) else { return .refuse }
    return LinkPolicy.decide(u, dashboardPort: port)
}

func isExternal(_ d: LinkDecision) -> Bool { if case .external = d { return true } else { return false } }

check(decide("http://127.0.0.1:8766/") == .allow, "dashboard root loads in the window")
check(decide("http://127.0.0.1:8766/job/5?x=1#a") == .allow, "dashboard page loads in the window")
check(decide("about:blank") == .allow, "the blank start page loads")
check(decide("about:srcdoc") == .refuse, "other about: pages are refused")
check(isExternal(decide("http://127.0.0.1:8765/")), "another port (the owner's daemon) opens outside")
check(isExternal(decide("http://127.0.0.1/")), "no port opens outside")
check(isExternal(decide("http://localhost:8766/")), "localhost by name opens outside, not in the window")
check(isExternal(decide("https://127.0.0.1:8766/")), "https on the dashboard port is not the dashboard")
check(decide("http://127.0.0.1:8766/", nil) != .allow, "nothing loads before the engine runs")
check(isExternal(decide("https://boards.greenhouse.io/acme/jobs/1")), "job posting opens in the browser")
check(isExternal(decide("http://127.0.0.1.evil.com:8766/")), "look-alike host is not the dashboard")
check(decide("http://127.0.0.1:8766@evil.com/") == .refuse, "credentials-style look-alike is refused")
check(decide("https://user:pw@example.com/") == .refuse, "URLs with credentials are refused")
check(decide("file:///etc/passwd") == .refuse, "file: is refused")
check(decide("javascript:alert(1)") == .refuse, "javascript: is refused")
check(decide("data:text/html,<script>1</script>") == .refuse, "data: is refused")
check(decide("x-apple.systempreferences:com.apple.preference.security") == .refuse, "app schemes are refused")
check(decide("vnc://10.0.0.1") == .refuse, "vnc: is refused")
check(isExternal(decide("mailto:hr@example.com")), "mailto opens the mail app")
check(decide("mailto:") == .refuse, "empty mailto is refused")
check(decide("HTTP://127.0.0.1:8766/") == .allow, "scheme case does not matter")
check(isExternal(decide("http://[::1]:8766/")), "IPv6 loopback is not the dashboard origin")
check(decide("http:///nohost") == .refuse, "a URL with no host is refused")

// ---- releases --------------------------------------------------------------------------------------------

check(Releases.parseVersion("0.3.1")! == (0, 3, 1), "plain version")
check(Releases.parseVersion("v1.10.0")! == (1, 10, 0), "v-prefixed version")
check(Releases.parseVersion(" v0.3.2 ")! == (0, 3, 2), "spaces around a version")
check(Releases.parseVersion("0.4.0-rc1") == nil, "pre-release ignored")
check(Releases.parseVersion("1.2") == nil, "two parts ignored")
check(Releases.parseVersion("1..2") == nil, "empty part ignored")
check(Releases.parseVersion("١.٢.٣") == nil, "non-ASCII digits ignored")
check(Releases.isNewer("0.4.1", than: "0.4.0"), "newer patch")
check(Releases.isNewer("0.10.0", than: "0.9.9"), "numeric, not text, comparison")
check(!Releases.isNewer("0.4.0", than: "0.4.0"), "same is not newer")
check(!Releases.isNewer("junk", than: "0.4.0"), "junk is not newer")
let repo = "AlphaIOmega/headstart"
check(Releases.pageOK("https://github.com/AlphaIOmega/headstart/releases/tag/v0.4.1", repo: repo), "release page ok")
check(!Releases.pageOK("https://github.com/AlphaIOmega/headstart-evil/releases/tag/v1", repo: repo), "look-alike repo")
check(!Releases.pageOK("https://github.com/Other/headstart/releases/tag/v1", repo: repo), "other owner")
check(!Releases.pageOK("http://github.com/AlphaIOmega/headstart/releases/tag/v1", repo: repo), "plain http")
check(!Releases.pageOK("https://github.com/AlphaIOmega/headstart/releases/x\"y", repo: repo), "quote in URL")
check(!Releases.pageOK("https://github.com/AlphaIOmega/headstart/releases/tag/v1", repo: ""), "no repo baked in")

// ---- where the app runs from -----------------------------------------------------------------------------

let home = "/Users/friend"
check(AppLocation.classify(bundlePath: "/Applications/Headstart.app", home: home) == .applications, "Applications")
check(AppLocation.classify(bundlePath: "/Users/friend/Applications/Headstart.app", home: home) == .applications,
      "~/Applications")
check(AppLocation.classify(bundlePath: "/private/var/folders/x/T/AppTranslocation/ABC/d/Headstart.app", home: home)
      == .translocated, "translocated")
check(AppLocation.classify(bundlePath: "/Volumes/Headstart 0.4.0/Headstart.app", home: home) == .diskImage, "disk image")
check(AppLocation.classify(bundlePath: "/Users/friend/Downloads/Headstart.app", home: home) == .elsewhere, "Downloads")
check(AppLocation.classify(bundlePath: "/Applications Old/Headstart.app", home: home) == .elsewhere, "prefix look-alike")

// ---- backoff ---------------------------------------------------------------------------------------------

var now = 0.0
let b = Backoff(base: 2, cap: 300, window: 600, maxCrashes: 5, clock: { now })
check((0..<4).map { _ in b.recordCrash() } == [2, 4, 8, 16], "backoff doubles")
check(b.recordCrash() == nil, "five crashes in ten minutes: give up")
b.reset()
check(b.recordCrash() == 2, "reset forgets")
now = 1000
check(b.recordCrash() == 2, "old crashes fall out of the window")
let capped = Backoff(base: 100, cap: 300, window: 10_000, maxCrashes: 99, clock: { 0 })
check((0..<4).map { _ in capped.recordCrash() } == [100, 200, 300, 300], "backoff is capped")

// ---- control lines ---------------------------------------------------------------------------------------

func obj(_ d: Data) -> [String: Any] { (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] ?? [:] }
let kl = Control.keyLine(String(repeating: "ab", count: 32))
check(kl.last == 0x0A && obj(kl.dropLast())["key"] as? String == String(repeating: "ab", count: 32), "key line")
check(obj(Control.keyLine(nil).dropLast())["key"] is NSNull, "null key line")
let cl = Control.commandLine("set_phone", id: 3, fields: ["on": true])
check(obj(cl.dropLast())["cmd"] as? String == "set_phone" && obj(cl.dropLast())["id"] as? Int == 3
      && obj(cl.dropLast())["on"] as? Bool == true, "command line")
check(!String(decoding: Control.commandLine("x", fields: ["t": "a\nb"]).dropLast(), as: UTF8.self).contains("\n"),
      "a newline inside a value cannot split a command")

func ev(_ s: String) -> EngineEvent? { EngineEvent.parse(Data(s.utf8)) }
check(ev(#"{"event":"listening","port":8766,"instance":"abc","version":"0.4.0","phone":false,"public_url":"http://127.0.0.1:8766"}"#)
      == .listening(port: 8766, instance: "abc", version: "0.4.0", phone: false, publicURL: "http://127.0.0.1:8766"),
      "listening event")
check(ev(#"{"event":"listening","port":true,"instance":"abc"}"#) == nil, "a Bool is not a port")
check(ev(#"{"event":"listening","port":70000,"instance":"abc"}"#) == nil, "port out of range")
check(ev(#"{"event":"listening","port":8766.5,"instance":"abc"}"#) == nil, "fractional port")
check(ev(#"{"event":"listening","port":8766,"instance":""}"#) == nil, "empty instance")
check(ev(#"{"event":"reply","id":7,"ok":true,"key":"k1"}"#) == .reply(id: 7, ok: true, fields: ["key": "k1"]), "reply")
if case .reply(_, _, let f)? = ev(#"{"event":"reply","id":1,"ok":true,"found":{"version":"0.4.1","url":"https://x"}}"#) {
    check(EngineEvent.nested(f["found"] ?? "") == ["version": "0.4.1", "url": "https://x"], "nested reply field")
} else { check(false, "nested reply parses") }
if case .reply(_, _, let f)? = ev(#"{"event":"reply","id":1,"ok":true,"found":null}"#) {
    check(f["found"] == "", "null reply field is empty")
} else { check(false, "null reply parses") }
check(ev(#"{"event":"stopping"}"#) == .stopping, "stopping")
check(ev(#"{"event":"new-thing"}"#) == .unknown("new-thing"), "unknown events are tolerated")
check(ev("[1,2]") == nil && ev("nope") == nil && ev(#"{"no":"event"}"#) == nil, "malformed lines dropped")

var lb = LineBuffer()
check(lb.feed(Data("a\nb".utf8)) == [Data("a".utf8)], "complete line out, partial kept")
check(lb.feed(Data("c\n\n".utf8)) == [Data("bc".utf8), Data()], "partial joined; empty line kept")
var big = LineBuffer()
let huge = Data(repeating: 0x61, count: Control.maxLine + 10)
check(big.feed(huge).isEmpty && big.oversized == 1, "over-long partial dropped")
check(big.feed(Data("tail\nok\n".utf8)) == [Data("ok".utf8)], "rest of over-long line discarded, next line kept")
var big2 = LineBuffer()
check(big2.feed(huge + Data("\nnext\n".utf8)) == [Data("next".utf8)] && big2.oversized == 1, "over-long whole line")

// ---- settings key ----------------------------------------------------------------------------------------

let k1 = SettingsKey.newKeyHex()!, k2 = SettingsKey.newKeyHex()!
check(SettingsKey.isKeyHex(k1) && k1 != k2, "fresh random keys")
check(!SettingsKey.isKeyHex(k1.uppercased()) || k1 == k1.uppercased(), "uppercase is not our format")
check(!SettingsKey.isKeyHex("zz" + k1.dropFirst(2)) && !SettingsKey.isKeyHex(String(k1.dropLast())), "malformed keys")

if CommandLine.arguments.contains("--keychain") {
    let sk = SettingsKey(service: "Headstart core check \(UUID().uuidString)")
    defer { sk.delete() }
    if case .failure(.keychain(let s)) = sk.read() { check(s == errSecItemNotFound, "absent before") }
    let made = sk.loadOrCreate()
    if case .success(let hex) = made {
        check(SettingsKey.isKeyHex(hex), "created key is well formed")
        check((try? sk.read().get()) == hex, "read back the same key")
        check((try? sk.loadOrCreate().get()) == hex, "second loadOrCreate keeps the key")
    } else {
        check(false, "create a Keychain item: \(made)")
    }
    check(sk.delete(), "delete")
    if case .failure(.keychain(let s)) = sk.read() { check(s == errSecItemNotFound, "absent after") }
    else { check(false, "absent after delete") }
}

print("\(passed) passed, \(failures) failed")
exit(failures == 0 ? 0 : 1)
