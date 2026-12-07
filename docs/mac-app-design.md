# Headstart for Mac: design

Status: design for version 0.4.0 (December 2026), not yet built. This turns the shareable Headstart into a
native macOS menu-bar app that friends can install from a disk image. Decisions the owner made are marked
**owner**. Everything else follows from those, from the Windows app's design (`windows-app-design.md`),
or from the security rules in section 8.

Owner decisions (2026-12-06):

- **Unsigned for now.** No Apple Developer Program yet, so no notarization. Signing can be added later
  without other changes (section 9.3).
- **Native Swift shell.** AppKit menu-bar app with a WKWebView window. The Python engine is bundled.
- **Apple silicon and Intel.** Two downloads, macOS 13.5 Ventura and newer (Playwright's bundled Node
  needs 13.5, so that is the floor).
- **Owner's own copy stays separate.** The launchd daemon (`com.headstart`) and its data are never
  touched. The app has its own data folder, bundle identifier and port, and a later, separate plan covers
  moving the owner onto it.

Carried over from the Windows decisions, unchanged: phone access off by default with one switch; updates
notify and open the GitHub release page but never download or run anything; keep awake only while
plugged in; each person runs their own copy; no telemetry.

## 1. What a friend experiences

1. On the project's GitHub Releases page they pick the download for their Mac: "Apple silicon (M1 or
   newer)" or "Intel". The guide says how to check (Apple menu → About This Mac → Chip or Processor). A
   wrong pick does not harm anything. The Intel build on an Apple silicon Mac runs under Rosetta and says
   once that the Apple silicon download is faster; the Apple silicon build on an Intel Mac does not open,
   and macOS itself says it is not supported on this Mac.
2. Optional, shown in the guide: one Terminal line to check the SHA-256 against `SHA256SUMS.txt`.
3. They open `Headstart-0.4.0-apple-silicon.dmg` and drag Headstart to Applications.
4. On first open, macOS says it cannot check Headstart for malicious software (**owner**: unsigned).
   - macOS 15 and newer: click Done, then System Settings → Privacy & Security → "Open Anyway", and
     enter their Mac password. The guide has screenshots.
   - macOS 13.5 and 14: Control-click the app → Open → Open.
   They do this once per new version.
5. If Headstart was opened straight from the disk image or Downloads, macOS runs it from a hidden,
   read-only copy ("App Translocation"). The app detects this and asks them to move it to Applications
   first: start at login and updates both break otherwise.
6. Headstart opens in its own window at the setup wizard, about fifteen minutes. A Headstart icon sits
   in the menu bar; a Dock icon appears only while the window is open.
7. Closing the window keeps Headstart watching from the menu bar. A one-time notification says so.
   Menu: Open Headstart · status line · Phone access · Keep awake while plugged in · Start at login ·
   Check for updates · Open data folder · Open log · About · Uninstall Headstart… · Quit Headstart.
8. Uninstall Headstart… stops it, removes the login item, asks whether to delete their data too
   (default: keep), and moves the app to the Trash. Dragging the app to the Trash also works; the data
   folder stays, as on Windows.

## 2. Processes

```
Headstart.app/Contents/MacOS/Headstart         Swift shell: menu-bar icon, window, supervisor, Keychain
 └─ Contents/Resources/engine/headstart-engine  Python engine: scanner, AI workers, dashboard on 127.0.0.1
     ├─ Chrome / Edge / Chromium (Playwright)   PDFs, careers pages, form prefill (on demand)
     └─ claude / codex / gemini CLI             plan-login AI (on demand, prompts only through stdin)
```

Two processes for the same reasons as on Windows: the engine is the long-running, network-facing,
AI-calling part, so a crash or leak there never takes down the menu-bar app, and the shell can restart it
with fresh memory.

- **Control channel.** The shell starts the engine with two private pipes and nothing else (no
  listening control socket, no environment secrets):
  - *shell → engine* (the engine's stdin): JSON lines. The first line carries the settings key
    (section 6). Later lines are commands: `entry_key` (a sign-in key for the window), `stop`.
  - *engine → shell* (file descriptor 3): JSON lines: `listening` (port, instance id), `entry_key`,
    `update` (a newer release found), `state`, `notice`.
  Only these two processes hold the pipes, so no other program can send commands or read replies.
- **Engine lifetime.** If the shell dies for any reason, the engine reads end-of-file on stdin and shuts
  down. This is the Mac counterpart of the Windows job object. The engine runs in its own process group,
  so a shutdown also ends its browser and AI command children. Graceful stop: the `stop` line, then
  SIGTERM after 10 s, then SIGKILL after 15 s.
- **Supervision.** Same as Windows: restart with backoff 2 s, 4 s, 8 s … 5 min. Five crashes in 10
  minutes stops retrying, the menu-bar icon shows a warning badge, and a notification offers "Open log".
  "Restart engine" in the menu resets the counter.
- **Readiness and identity.** The shell trusts the `listening` line from its own child, then confirms
  `GET /health` on that port returns the same random instance id. It never shows a different program
  that happens to be on the port (for example the owner's own daemon on 8765).
- **Port.** 8765 by default, else 8766–8784. This code already exists in `desktop/engine.py` and is
  shared with Windows. On the owner's Mac the app will normally get 8766, because the daemon holds 8765.
- **Single instance.** LaunchServices normally keeps one copy per app. Two copies (one translocated, one
  in Applications) are still possible, so the shell also takes an exclusive `flock` on
  `data/app.lock`. A second copy activates the first and exits.

## 3. The window

- `WKWebView` with the default persistent data store for the bundle, kept apart from Safari and the
  person's other browsers, so the dashboard's session cookie lives only there.
- **Signing in without typing the password.** The shell asks the engine for a single-use, 2-minute
  entry key over the control pipe (existing `onboarding.new_entry_key`, stored hashed) and loads
  `/setup/enter?key=…&next=/`. The engine accepts it only from loopback, as today.
- **Navigation policy** (`WKNavigationDelegate`): only `http://127.0.0.1:<engine port>` loads in the
  window. Any other `http`/`https` link opens in the default browser (`NSWorkspace`). Every other scheme
  (`file:`, `javascript:`, custom app schemes) is refused. `target=_blank` and `window.open` follow the
  same rule. A redirect off the dashboard is cancelled and opened outside.
- **Downloads** (résumé PDF and DOCX, calendar files): `WKDownload` with a Save panel. Nothing is
  saved without the person choosing where.
- **Uploads** (LinkedIn PDF, résumés): the standard Open panel (`runOpenPanelWith`), limited to the types
  the page asks for.
- **JavaScript dialogs:** `alert`, `confirm` and `prompt` become native sheets, so the dashboard's
  "Are you sure?" checks keep working.
- **No JavaScript bridge into Swift.** Windows needed one only for opening external links; here the
  navigation delegate does that, so web content has no way to call native code.
- **Closing and quitting.** ⌘W or the close button hides the window and the Dock icon. ⌘Q, or Quit
  in the menu-bar menu, quits after a one-time explanation that job watching stops until Headstart is
  opened again.
- Standard Edit menu (copy, paste, undo, select all), so text fields behave as they do in any Mac app. No
  ⌘F find: WKWebView has no built-in find bar on macOS, and a hand-made one is not worth it for a
  dashboard. Window tabbing is off, so the View menu has no tab items.

## 4. Where things live

| What | Where | Notes |
|---|---|---|
| Program | `/Applications/Headstart.app` | dragged there by the person |
| Settings, career bank, answers | `~/Library/Application Support/Headstart/config/` | `HEADSTART_HOME` points at the parent |
| Database, packets, logs, backups | `~/Library/Application Support/Headstart/data/` | folder made `0700` |
| Settings key | login Keychain, service "Headstart settings key" | section 6 |
| Window storage | `~/Library/WebKit/<bundle id>/` | managed by WebKit |
| Login item | System Settings → General → Login Items | `SMAppService.mainApp` |
| Downloaded Chromium (only if no Chrome or Edge) | `…/Headstart/browsers/` | section 5 |

Application Support is not synced by iCloud (Desktop and Documents can be). Bundle identifier:
`io.github.alphaiomega.headstart`, which differs from the owner's launchd label.

## 5. Settings that differ on the Mac build

| Setting | Mac default | Why |
|---|---|---|
| `dashboard.host` | `127.0.0.1` | phone access off by default |
| `dashboard.public_url` | `http://127.0.0.1:<port>` | push links work on the Mac |
| `dashboard.password` | random, always set | same rule as Windows |
| `apply.browser_channel` | `chrome` if Google Chrome is installed, else `msedge` if Edge is, else the downloaded Chromium | most Macs have Chrome; Safari cannot be driven by Playwright |
| secrets | sealed with the Keychain settings key | section 6 |

**No Chrome or Edge.** PDFs, careers pages and prefill need a Chromium browser. Setup and `doctor` say
so and offer one button, "Download Chromium" (a few hundred MB). It runs Playwright's own installer for its
matching Chromium into Headstart's folder. It never runs without that click.

**AI command tools.** Apps opened from Finder get a minimal PATH. The existing `llm.find_cli` already
looks in `~/.local/bin`, Homebrew and the Claude desktop app's bundled CLI. The engine also prepends
those folders to its children's PATH so Node-based CLIs (codex, gemini) find `node`.

`HEADSTART_APP=mac` marks the build. `service.desktop_app()` returns true for `mac` as well as
`windows`, so `headstart service …` refuses to install a second, launchd copy beside the app, and
`doctor` reports the app's engine.

## 6. Secrets at rest: Keychain

Mac counterpart of DPAPI. Paths: the same `secretbox.SECRET_PATHS` (AI key, dashboard password and TOTP
secret, ntfy token and topic, mailbox password, Alpha Vantage key).

- On first launch the shell creates a random 256-bit **settings key** as a generic-password item in the
  person's login Keychain. Only Headstart can read it without asking (the Keychain's own access list).
- The shell hands the key to the engine as the first line on its stdin pipe: never on the command line
  or in the environment, both of which other processes and the engine's own children can see.
- The engine writes each secret as `kc:v1:<base64>`: AES-256-CBC (CommonCrypto, part of macOS) then
  HMAC-SHA-256 over the IV and ciphertext, with separate encryption and MAC keys derived from the settings
  key by HKDF. This is the same encrypt-then-MAC construction as Fernet, with no new Python dependency.
  The tag is checked in constant time before anything is decrypted.
- A copied `config.yaml`, a Time Machine backup or a zip sent "to look at the logs" carries no usable
  secret. A value that cannot be decrypted reads as blank and Setup asks again, exactly as on Windows.
- **Re-approval after updates.** The Keychain recognises an app by its code signature. An unsigned
  (ad-hoc signed) build gets a new signature with every version, so after each update macOS asks once:
  "Headstart wants to use … in your keychain", answered with Always Allow and the Mac password. The
  guide explains this. There is a free way to avoid it (section 9.2).
- If the Keychain is locked or refuses, the engine runs, secrets read as blank, and the window explains
  what happened. It never falls back to writing secrets in plain text.

## 7. Menu-bar switches

- **Phone access (off by default).** It explains what it does, then sets `dashboard.host` to `0.0.0.0`
  and `public_url` to the Mac's LAN address, and restarts the engine. No administrator rights are needed
  on a Mac. If the macOS firewall is on, macOS asks once whether `headstart-engine` may accept incoming
  connections (again after each unsigned update). The dashboard password, sign-in lockout, private-network
  allow-list, Host and Origin checks all still apply. Turning it off goes back to `127.0.0.1`.
- **Keep awake while plugged in (on by default).** An IOKit `PreventSystemSleep` assertion while the
  switch is on. macOS honours that assertion only on mains power, so it is automatically "only while
  plugged in". The display can still sleep. A closed lid on battery still sleeps; the guide says so.
- **Start at login.** `SMAppService.mainApp` register and unregister. If macOS reports that it needs the
  person's approval, the item opens Login Items settings.
- **Check for updates (on by default).** The engine runs the existing `desktop/updates.py` check at
  start and every 24 h and sends an `update` line. The shell re-checks the URL prefix before showing
  "Update available: 0.4.1", and clicking only opens the release page.

## 8. Security

### 8.1 What we defend against

The same table as Windows (section 7.1 there): websites the person visits (CSRF, DNS rebinding); other
devices on the network; other accounts on the Mac; hostile job postings; tampered downloads (partly:
checksum and build provenance, no Apple signature); supply chain; accidental secret leaks. Out of scope:
malware already running as the person, or an administrator.

### 8.2 Controls

1. Already shipped and shared with Windows: loopback by default; Host allow-list; Origin check; password
   always set; hashed sessions with an HttpOnly, SameSite cookie; sign-in lockout; optional TOTP;
   `X-Frame-Options: DENY`; posting text wrapped as untrusted data in prompts; the truth gate; prefill
   never submits, never solves CAPTCHAs, never answers EEO questions.
2. **Control channel** is two inherited pipes. Nothing listens for commands.
3. **Window** loads only the dashboard origin, has no native bridge, and saves or opens files only
   through panels the person uses (section 3).
4. **Secrets** sealed with a Keychain-held key (section 6); `config.yaml` stays `0600` and the
   Application Support folder `0700`.
5. **Hardened Runtime** on both executables, even unsigned. It blocks code injection through
   `DYLD_` variables and debugger attachment. Entitlements are the minimum the build is shown to need
   (expected: unsigned executable memory for Python's ctypes callbacks, JIT for Playwright's Node driver,
   library validation off for the bundled Python libraries). Each one is listed and justified in
   `packaging/macos/` and removed if the built app runs without it.
6. **No App Sandbox.** It would block the AI command tools, Playwright's browser and the career-bank
   files. This is the same trade-off every Developer ID app that drives other programs makes. Stated, not
   hidden.
7. **Child processes:** prompts and posting text only through stdin (existing); never through a shell.
8. **No elevation, ever.** Nothing in the Mac app asks for administrator rights.
9. **Updates inform only**; nothing is downloaded or run, apart from Chromium on the person's click
   (section 5), which comes from Playwright's official download host and is checked by Playwright.
10. **Logs stay local**; no telemetry, no crash upload. Logs never contain secret values (existing rule).

### 8.3 Build and release integrity

- Built only on GitHub Actions: `macos-15` (Apple silicon) and `macos-15-intel` runners. Actions pinned
  to full commit SHAs. Read-only permissions except the release job.
- Python packages from a hash-locked `packaging/macos/requirements.lock` (`pip --require-hashes`),
  covering both architectures' wheels. The Swift shell uses only Apple frameworks: no Swift packages.
- PyInstaller `--onedir` for the engine (no one-file self-extraction), placed inside the app bundle.
  Every Mach-O file is signed inside-out, then the bundle is verified with
  `codesign --verify --deep --strict`.
- A tag `v*` adds both disk images, their checksums and a GitHub build-provenance attestation to the same
  draft release as the Windows installer (`packaging/release-draft.sh`, shared by both workflows: it
  creates or adds to the draft, merges one `SHA256SUMS.txt`, and refuses to touch a published release;
  the two release jobs share a concurrency group so they take turns). The owner reviews and publishes it.
- Release builds must carry the pinned signature: `build.sh` with `RELEASE=1` compares the app's
  designated requirement with `packaging/macos/designated-requirement.txt`. The signing secret reaches
  only the build job's steps on pushes and tags; pull requests build ad-hoc signed. `gh attestation verify`
  proves which workflow built a file.
- The public tree is still generated by `tools/public_tree.py` with its leak scan; the Mac files are added
  to its allow-list.

## 9. Known limitations, stated plainly

### 9.1 Unsigned

macOS warns on first open and on every new version, and the friend has to approve it in System
Settings. The checksum and provenance prove a download is the published one; they do not remove the
warning. A friend whose Mac is managed by an employer may be unable to approve it at all.

### 9.2 Keychain re-approval (and a free fix, needs the owner's OK)

Without a stable signature, each update triggers one Keychain prompt and, with the firewall on, one
firewall prompt. **Recommended:** a free, self-made code-signing certificate kept only as a GitHub
Actions secret. It gives every release the same signing identity, so the Keychain and firewall remember
Headstart across updates. To Gatekeeper it is no different from unsigned: the "Open Anyway" step stays.
This needs one secret added to the repository (the owner runs one `gh secret set` command, or approves
me running it). Without it, everything still works, with the prompt once per update.

### 9.3 Adding Apple signing later

Enrolling in the Apple Developer Program changes only the release job: sign with the Developer ID
certificate, submit to notarization, staple. Friends would then double-click and open with no warning,
and the Keychain prompt goes away for good.

### 9.4 Other

- Phone access is plain HTTP on the home network, as on Windows; the guide recommends Tailscale.
- Push notifications use public ntfy.sh with a random topic; an access token can be set.
- A Mac with no Chrome or Edge needs the one-time Chromium download for PDFs and prefill.
- macOS 13.5 is the stated minimum, but GitHub's oldest runner is macOS 14 and this Mac runs macOS 27.
  13.5 is untested until a friend with it tries.

## 10. Build, test and release

Layout:

```
packaging/macos/
  Package.swift                    SwiftPM: HeadstartCore (logic) + Headstart (app) + core-checks
  Sources/HeadstartCore/           URL policy, version compare, control-line parsing, translocation,
                                   backoff, Keychain wrapper: no AppKit, testable
  Sources/Headstart/               AppKit: menu bar, window, supervisor, login item, power, notifications
  Sources/CoreChecks/              test runner for HeadstartCore (this Mac's Command Line Tools have no
                                   XCTest; CI runs the same checks)
  Info.plist.in, engine.spec (PyInstaller), engine_entry.py
  app / engine / node .entitlements  none / disable-library-validation / allow-jit
  designated-requirement.txt       the signature every release must carry
  make-signing-identity.sh         makes the self-made signing identity (owner, once)
  build.sh                         engine → swift build → assemble .app → sign → verify → DMG → SHA256SUMS
  test-app.sh                      end-to-end check of a built app (below)
  requirements.in / requirements.lock
headstart/desktop/
  control.py                       the engine's side of the control pipes (new, shared tests)
  macsecrets.py                    kc:v1 seal/unseal with CommonCrypto (new)
  engine.py, paths.py, prefs.py, main.py   Mac branches added beside the Windows ones
.github/workflows/macos.yml
packaging/release-draft.sh         adds files to the tag's draft release (Windows and Mac)
tests/test_mac_packaging.py        lock, spec, entitlements, minimum macOS and shared names stay in step
docs/mac-test-checklist.md         manual checks on a real Mac (also run here)
README.md                          "Install on Mac" section for friends
```

Tests:

- **Python** (pytest, on this Mac and on both runners): control-pipe protocol, stop on stdin EOF,
  `kc:v1` round trip, wrong key, tampered tag, truncated value, and the reads-as-blank rule; Mac
  first-run defaults (browser choice); `desktop_app()` for mac; the full existing suite.
- **Swift core checks:** navigation policy (dashboard allowed, other http/https external, every other
  scheme refused, look-alike hosts such as `127.0.0.1.evil.com` and `127.0.0.1@evil.com`), update URL
  prefix, version compare, control-line parsing including malformed and oversized lines, translocation
  detection, backoff and crash counting.
- **test-app.sh** on each runner and on this Mac: `codesign --verify --deep --strict`; hardened-runtime
  flag present; architecture matches; `headstart-engine --smoke` against a scratch folder; the app started
  with a scratch home brings up a healthy engine (the `/health` instance matches); killing the shell with
  SIGKILL ends the engine within 5 s (no orphans); a second launch does not start a second engine; Quit
  ends both; the DMG mounts and contains the app and an Applications link.
- **On this Mac, by me:** the full checklist with a scratch data folder and a test Keychain item named
  "Headstart settings key (test)", deleted afterwards. The owner's live daemon, its port and its data are
  not touched; I will check `launchctl print gui/$(id -u)/com.headstart` before and after.
- **Not testable by me:** Intel hardware outside CI, macOS 13.5, a friend's first-open Gatekeeper flow from
  a real download (I can reproduce it by adding the quarantine mark to a local copy).

Order of work: (1) engine side in Python with tests; (2) Swift core and checks; (3) Swift app; (4)
packaging and local build on this Mac; (5) test-app.sh and the manual checklist here; (6) CI workflow;
(7) guide and README; (8) public tree, then a branch, CI green, tag and draft release only with the
owner's go-ahead.
