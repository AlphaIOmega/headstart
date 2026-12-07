# Windows test checklist (real PC)

GitHub Actions already checks every build on a clean Windows runner (`packaging/windows/test-install.ps1`):
silent install, the files, the shortcut and sign-in entry, the engine serving its bundled pages in UTF-8
mode, `headstart-cli doctor`, the tray app starting and stopping its engine, a reinstall over a running
copy, and a silent uninstall that keeps the data. It also runs the test suite on Windows with Microsoft
Edge.

A runner cannot look at the screen, click, sign out, sleep, or use a phone. Do the steps below on a real
Windows 10 or 11 PC before handing a release to friends. Use a standard (non-administrator) Windows
account if you can, because most friends' PCs are set up that way. About 45 minutes.

Write down anything that looks wrong, with the time, and attach `%LOCALAPPDATA%\Headstart\data\app.log`
and `headstart.log` (tray menu → Open log).

## 1. Download and install

- [ ] Download the installer from the draft release. In PowerShell, `Get-FileHash <file>` matches the
      hash in the release notes and in `SHA256SUMS.txt`.
- [ ] Optional: `gh attestation verify <file> --repo <owner>/<repo>` reports a verified attestation.
- [ ] Running it shows SmartScreen's "Windows protected your PC". **More info → Run anyway** works.
      No UAC (administrator) prompt appears at any point of the install.
- [ ] The tasks page offers "Start Headstart when I sign in" (ticked) and "desktop icon" (unticked).
- [ ] The finish page offers "Open Headstart now"; leaving it ticked opens the window.
- [ ] Settings → Apps lists Headstart with the right version. Start menu has Headstart.

## 2. Window and first run

- [ ] The window opens on the setup page, already signed in (no password asked on this PC).
- [ ] The title bar and taskbar show the Headstart icon (not a Python or blank icon), and pinning the
      taskbar button then starting from the pin gives one button, not two.
- [ ] Ctrl + mouse wheel zooms; text can be selected and copied.
- [ ] Clicking a link to an outside site (for example a job posting) opens the default browser, not
      the Headstart window.
- [ ] Downloading a document (a resume PDF) offers a Save dialog and the file opens.
- [ ] Walk through setup far enough to connect an AI and save. Close and reopen the window: you are
      still signed in and the settings stayed.

## 3. Tray

- [ ] Closing the window (X) leaves the icon in the tray. The first time, a note explains that
      Headstart keeps running there.
- [ ] Left-click (or double-click) the icon reopens the window. Running `Headstart` from the Start
      menu while it is running brings the same window forward; no second tray icon appears.
- [ ] The menu's status line reads "Running: watching job boards" after start-up. The icon has no
      warning dot.
- [ ] **Restart engine**: the dot turns amber briefly, then goes away; the window reloads by itself.
- [ ] **Open data folder** opens `%LOCALAPPDATA%\Headstart`. **Open log** opens the log.
- [ ] **About** shows the version, data folder and repository.
- [ ] Task Manager: one `Headstart.exe` for the app and one for the engine. No console windows ever
      flash up (watch while the AI drafts something and while a PDF is made).
- [ ] End the engine process (the one with the higher memory use) in Task Manager. Within seconds
      the app starts a new one and the dashboard works again.
- [ ] Restart Windows Explorer (Task Manager → Windows Explorer → Restart). The tray icon comes back.
- [ ] **Quit Headstart**: the icon and both processes go away within about 15 seconds.

## 4. Sign-in start

- [ ] Sign out and back in (or restart). The tray icon appears without a window opening.
- [ ] Untick **Start when I sign in** in the menu, sign out and in: Headstart does not start.
      Tick it again: it does.
- [ ] Task Manager → Startup apps lists Headstart. Disable it there; the tray menu then shows the
      option unticked.

## 5. Keep awake

- [ ] On mains power with **Keep this PC awake while plugged in** ticked: `powercfg /requests` (in
      an administrator PowerShell) lists Headstart.exe under SYSTEM.
- [ ] Unplug a laptop: within a minute the request disappears. Plug back in: it returns.
- [ ] Untick the option: the request disappears.
- [ ] With the option on and plugged in, leave the PC idle past its sleep time: it stays awake (the
      screen may still turn off, which is fine).

## 6. Phone access

- [ ] Off at first: from a phone on the same Wi-Fi, `http://<PC's IP>:8765` does not load.
- [ ] Turn **Phone access** on: one UAC prompt (on a standard account it asks for an administrator
      password). After approving, the engine restarts and the tray shows the phone address.
- [ ] Declining the UAC prompt leaves phone access off and says so.
- [ ] The phone loads the address and asks for the dashboard password, then works.
- [ ] Windows Defender Firewall → Advanced settings → Inbound rules: two "Headstart" rules, Allow on
      Private and Block on Public.
- [ ] Switch the Wi-Fi network's profile to Public (Settings → Network → Wi-Fi → network properties):
      the phone can no longer connect. Switch it back to Private.
- [ ] Turn phone access off: one UAC prompt; the rules are gone; the phone cannot connect.

## 7. Secrets

- [ ] Open `%LOCALAPPDATA%\Headstart\config\config.yaml` in Notepad. The dashboard password, API key
      and push topic show as `dpapi:v1:...`, never in plain text.
- [ ] Restart the PC: Headstart still has the AI connection and password (they decrypt).
- [ ] Optional, if you have a second Windows account: copy `config.yaml` into that account's
      Headstart folder; the secrets come out empty there (and the log names which ones), rather than
      readable.

## 8. Updates

- [ ] With an older version installed and a newer release published, the tray menu shows "Update
      available" within about two minutes of starting Headstart. Clicking it opens the release page
      in the browser. Nothing downloads by itself.
- [ ] Run the newer installer while Headstart is running: the old copy quits by itself, the
      install finishes, and the tasks page is not shown again. Afterwards the settings and data are
      all there, and the "Start when I sign in" choice is what you left it as.

## 9. Without WebView2 (optional, on a VM)

- [ ] On a PC without the WebView2 Runtime, the installer's last step says so, and Headstart opens
      the dashboard in the default browser instead of its own window. Everything else works.

## 10. Uninstall

- [ ] Settings → Apps → Headstart → Uninstall. If phone access was ever on, one UAC prompt removes the
      firewall rules (declining just leaves two inert rules).
- [ ] It asks whether to delete your data, with **No** as the default. Choose No:
      `%LOCALAPPDATA%\Headstart` is still there, and reinstalling picks up where you left off.
- [ ] Uninstall again and choose Yes: the folder is gone.
- [ ] Afterwards: no Headstart in the Start menu, no tray icon after signing in again, no "Headstart"
      value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, and
      `%LOCALAPPDATA%\Programs\Headstart` is gone.
