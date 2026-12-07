# Mac test checklist (real Mac)

GitHub Actions checks every build on clean Apple silicon and Intel runners (`packaging/macos/test-app.sh`):
the signature, Hardened Runtime and entitlements, the architecture, the engine's smoke test, the app starting
its engine as a child in its own process group, the dashboard on loopback only with its Host and Origin
checks, secrets sealed with the Keychain key (`kc:v1`), private file modes, a second copy exiting, the
engine stopping when the app is killed or quits, and the disk image's contents. It also runs the test suite.

A runner cannot look at the screen, click a macOS prompt, log out, sleep, or use a phone. Do the steps
below on a real Mac before handing a release to friends, starting from a Mac that has never had Headstart
(or after the uninstall in section 11). Use a standard (non-administrator) account if you can. About 45
minutes. Do not use the owner's own Mac account if its launchd copy (`com.headstart`) runs there: the app
keeps to its own folder and port, but a clean account shows what a friend sees.

Write down anything that looks wrong, with the time, and attach `~/Library/Application Support/Headstart/
data/app.log` and `headstart.log` (menu-bar icon → Open log).

## 1. Download and check

- [ ] Download the right disk image from the draft release (Apple menu → About This Mac → Chip: "Apple"
      means apple-silicon, "Intel" means intel).
- [ ] In Terminal, `shasum -a 256 ~/Downloads/Headstart-*.dmg` matches the line in `SHA256SUMS.txt`.
- [ ] Optional: `gh attestation verify <file> --repo <owner>/<repo>` reports a verified attestation.
- [ ] Opening the disk image shows Headstart and an Applications folder. Drag Headstart onto Applications.

## 2. First open (Gatekeeper)

- [ ] Opening Headstart from Applications says Apple cannot check it for malicious software.
  - macOS 15 and newer: **Done**, then System Settings → Privacy & Security → scroll down → **Open
    Anyway** → enter the Mac password → **Open Anyway** again. Headstart starts.
  - macOS 13.5 and 14: Control-click Headstart → **Open** → **Open**. Headstart starts.
- [ ] No other security prompt appears at first open (no Keychain password, no "wants to access" dialog).
- [ ] Opening it again later starts it straight away, with no warning.

## 3. Wrong place

- [ ] Eject nothing; instead open Headstart straight from the disk image. It asks you to move it to
      Applications, offering **Open Applications Folder**, **Quit** and **Run This Once**. Quit.
- [ ] Same from a copy in Downloads that was never moved (macOS's hidden "translocated" copy): same
      question.

## 4. Window and first run

- [ ] The window opens on step 1 of setup, already signed in (no password asked).
- [ ] No Dock icon; a binoculars icon in the menu bar. The app menu has About, Hide, Quit; Edit has Undo,
      Cut, Copy, Paste, Select All; View has Reload Page, Actual Size, Zoom In/Out, Enter Full Screen and
      no "Show Tab Bar".
- [ ] Typing in fields works, ⌘C / ⌘V copy and paste text (also from another app), ⌘A selects all in a
      field, Undo works.
- [ ] ⌘+ and ⌘- zoom, ⌘0 resets, ⌘R reloads and you stay signed in.
- [ ] "Choose resume files" opens a file sheet over the window; Cancel closes it; picking a PDF uploads it.
- [ ] A link to an outside site (a job posting, the LinkedIn help link) opens in the default browser,
      not in the Headstart window.
- [ ] Downloading a document (a resume PDF) offers a Save sheet; the saved file opens.
- [ ] macOS says Headstart was added to Login Items (Start at login is on by default).
- [ ] Walk through setup far enough to connect an AI and save. Close the window (⌘W) and reopen it from
      the menu bar: still signed in, settings kept. The first close sends one notification that
      Headstart keeps running in the menu bar (allow notifications when macOS asks).

## 5. Menu bar

- [ ] The status line reads "Running: watching job boards".
- [ ] **Open Headstart** brings the window forward. Opening Headstart again from Applications or
      Spotlight while it runs brings the same window; no second menu-bar icon.
- [ ] **Restart engine**: the window shows "Restarting Headstart…" then the dashboard returns by itself.
- [ ] **Open data folder** opens `~/Library/Application Support/Headstart`. **Open log** opens the log
      in TextEdit.
- [ ] **About Headstart** shows the version, commit, data folder, log and repository.
- [ ] Activity Monitor: one `Headstart` and one `headstart-engine`. Force-quit `headstart-engine`:
      within seconds a new one starts and the dashboard works again.
- [ ] **Quit Headstart** asks first (with "Don't ask again"); Quit makes the icon and both processes go
      away within about 15 seconds.

## 6. Login start

- [ ] Log out and back in (or restart). The menu-bar icon appears without the window opening.
- [ ] Untick **Start at login**, log out and in: Headstart does not start. Tick it again: it does.
- [ ] System Settings → General → Login Items lists Headstart. Turn it off there; the menu shows the
      option unticked.

## 7. Keep awake

- [ ] On power with **Keep awake while plugged in** ticked: `pmset -g assertions` lists Headstart
      with PreventSystemSleep.
- [ ] Unplug a laptop: within a minute the assertion goes. Plug back in: it returns.
- [ ] Untick the option: the assertion goes.

## 8. Phone access

- [ ] Off at first: from a phone on the same Wi-Fi, `http://<Mac's IP>:8765` does not load (8766 if
      something else already held 8765 when Headstart started; the Phone access dialog shows the real one).
- [ ] **Phone access** asks first, then shows the phone address and password. If the macOS firewall is
      on, macOS asks once whether headstart-engine may accept incoming connections: Allow.
- [ ] The phone loads the address, asks for the password, then works.
- [ ] Turn phone access off: the phone can no longer connect.

## 9. Secrets

- [ ] Open `~/Library/Application Support/Headstart/config/config.yaml` in TextEdit. The dashboard
      password, API key and push topic show as `kc:v1:...`, never in plain text.
- [ ] Keychain Access → login → "Headstart settings key" exists, and its Access Control lists Headstart.
- [ ] Restart the Mac: Headstart still has the AI connection and password.
- [ ] In Terminal, `/Applications/Headstart.app/Contents/Resources/engine/headstart-engine doctor`
      asks once for Keychain access (Always Allow is fine) and reports no problems.

## 10. Updates and the browser

- [ ] With an older version installed and a newer release published, the menu shows "Update available"
      within about two minutes and a notification says so. Clicking it opens the release page; nothing
      downloads by itself.
- [ ] Quit, drag the newer Headstart over the old one in Applications (Replace), open it ("Open Anyway"
      once more): settings and data are all there, and **no Keychain prompt** appears (the signature is
      the same self-made identity).
- [ ] On a Mac without Chrome or Edge: the System page offers **Download Chromium**; it downloads
      Chromium into Headstart's folder and the page reloads when done; making a PDF then works.

## 11. Uninstall

- [ ] Menu bar → **Uninstall Headstart…** with the data box unticked: the app goes to the Trash, the
      Login Item is gone, `~/Library/Application Support/Headstart` is still there.
- [ ] Reinstall, check your data is back, then uninstall with the data box ticked: the data folder goes to
      the Trash and Keychain Access no longer lists "Headstart settings key".
- [ ] Afterwards nothing is left in Login Items, `~/Library/Preferences/io.github.alphaiomega.headstart.plist`
      and `~/Library/WebKit/io.github.alphaiomega.headstart` are gone.

## 12. Intel (if available)

- [ ] On an Intel Mac, the intel disk image passes sections 2, 4 and 5.
- [ ] On an Apple silicon Mac, the intel build opens (Rosetta may ask to install first) and says once that
      the Apple silicon download is faster. The apple-silicon build on an Intel Mac does not open, and
      macOS says it is not supported on this Mac.
