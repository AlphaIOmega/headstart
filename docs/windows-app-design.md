# Headstart for Windows: design

Status: design for version 0.3.0 (December 2026). This turns the shareable Headstart into an installable
Windows application that runs in the notification area (the "tray"). Every decision below was either
made by the owner (marked **owner**) or follows from those decisions and the security rules at the end.

## 1. What a friend experiences

1. They download `Headstart-Setup-0.3.0.exe` from the project's GitHub Releases page and check its
   SHA-256 against the one printed on that page (the guide shows the one PowerShell line to do this).
2. Windows SmartScreen says "Windows protected your PC" because the installer is not code-signed
   (**owner**: unsigned for now). They click "More info → Run anyway".
3. The installer needs no administrator rights. It installs for that Windows user only, offers
   "Start Headstart when I sign in" (ticked) and "Desktop shortcut" (unticked), and opens Headstart.
4. Headstart opens in its own window (**owner**) at the setup wizard: about fifteen minutes.
5. Closing the window keeps Headstart running in the tray; a one-time balloon says so. The tray icon's
   menu: Open Headstart · status line · Phone access · Keep awake while plugged in · Start when I sign in
   · Check for updates · Open data folder · Open log · About · Quit Headstart.
6. When a new version is published, the tray shows "Update available" and the menu item opens the
   Releases page. Nothing is downloaded or run by Headstart itself (**owner**).
7. Uninstalling (Settings → Apps) stops Headstart, removes the program and the sign-in entry, and asks
   whether to also delete their data (default: keep).

## 2. Processes

```
Headstart.exe                          the "shell": tray icon, app window, supervisor   (1 per Windows user)
 ├─ Headstart.exe --engine             scanner, AI workers, dashboard on 127.0.0.1     (child, restarted on crash)
 │   └─ msedge (headless, Playwright)  PDFs, careers pages, form prefill               (on demand)
 └─ msedgewebview2.exe                 renders the app window (managed by WebView2)
headstart-cli.exe                      console copy for support: `headstart-cli doctor`
```

Why two processes rather than one: the engine is the long-running, network-facing, AI-calling part.
Keeping it in its own process means a crash or leak there never takes the tray down, the shell can
restart it cleanly (fresh imports, fresh memory), and the shell stays tiny and responsive.

- **Single instance.** The shell holds the named mutex `Local\Headstart.Shell.v1` (per Windows sign-in
  session). A second launch signals the event `Local\Headstart.Show.v1` (the first instance shows its
  window) and exits. `Headstart.exe --quit` signals `Local\Headstart.Quit.v1` and waits; the installer
  and uninstaller use it.
- **Engine lifetime.** The shell starts the engine inside a Windows Job Object with
  `KILL_ON_JOB_CLOSE`, so the engine can never outlive the shell, even if the shell is killed. Graceful
  stop: the shell sets `Local\Headstart.EngineStop.<pid>`; the engine shuts down (finishes the current
  database write, stops uvicorn) and exits; after 15 s the shell terminates it.
- **Supervision.** Restart with backoff 2 s, 4 s, 8 s … 5 min. Five crashes inside 10 minutes stops
  retrying, turns the tray icon amber and shows a balloon with "Open log". "Restart engine" in the menu
  resets the counter.
- **Readiness and identity.** The engine binds its port, then writes `data\runtime.json`
  (`port`, `pid`, random `instance` id) atomically. The shell waits for that file and for
  `GET /health` to return the same `instance`, so it never shows another program that happens to be
  on the port.
- **Port.** 8765 by default. If it is taken, the engine tries 8766–8784 and records the one it got in
  `runtime.json` (config is not rewritten).

## 3. The app window

- pywebview 6 on the WebView2 runtime (`gui="edgechromium"`, never the Internet Explorer fallback).
  WebView2 ships with Windows 11 and current Windows 10. If it is missing, the shell runs tray-only and
  "Open Headstart" opens the default browser; the installer points to Microsoft's WebView2 page.
- Persistent profile in `%LOCALAPPDATA%\Headstart\webview` (`private_mode=False`), separate from the
  person's own browsers, so the dashboard's session cookie lives only there.
- **Signing in without typing the password.** When it first loads the window, the shell creates a
  single-use, 2-minute entry key (existing `onboarding.new_entry_key`, stored hashed in the database)
  and loads `/setup/enter?key=…&next=/`. The engine honours it only from a loopback client.
- **Links to other sites** (job postings, provider pages) open in the person's default browser: a
  capture-phase click handler injected on every page load routes any link whose origin is not the
  dashboard to a one-method JS bridge `open_external(url)`, which accepts only `http`/`https` URLs. A
  page that somehow ends up off-origin is sent back to the dashboard on load.
- Downloads (resume PDFs, DOCX, ICS) use the standard Save dialog (`ALLOW_DOWNLOADS`).
- Closing the window hides it (the `closing` handler returns False). Quit is only in the tray menu.

## 4. Where things live

| What | Where | Notes |
|---|---|---|
| Program | `%LOCALAPPDATA%\Programs\Headstart\` | per-user install, no admin |
| Settings, career bank, answers | `%LOCALAPPDATA%\Headstart\config\` | `HEADSTART_HOME` points here |
| Database, packets, logs, backups | `%LOCALAPPDATA%\Headstart\data\` | |
| Window profile | `%LOCALAPPDATA%\Headstart\webview\` | |
| Start at sign-in | `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\Headstart` | `"…\Headstart.exe" --background` |

`%LOCALAPPDATA%` is readable only by that user, SYSTEM and administrators, and is not synced by
OneDrive (Documents and Desktop are). The installer never writes anywhere else, and nothing goes into
`HKLM` or `Program Files`.

## 5. Settings that differ on the desktop build

| Setting | Desktop default | Why |
|---|---|---|
| `dashboard.host` | `127.0.0.1` | phone access off by default (**owner**) |
| `dashboard.public_url` | `http://127.0.0.1:<port>` | push links work on the PC |
| `dashboard.password` | random, always set | an empty password would open the dashboard to every local process |
| `apply.browser_channel` | `msedge` | Edge is on every Windows 10/11 PC: no 150 MB Chromium download |
| `ai` secrets | DPAPI-encrypted in config.yaml | see 7.4 |

## 6. Owner-facing switches in the tray

- **Phone access (off by default, owner).** Turning it on explains what it does, then asks Windows for
  administrator approval once (UAC) to add two firewall rules for `Headstart.exe` on the dashboard
  port: allow on **Private** networks, block on **Public** networks. The engine then listens on all
  interfaces and `public_url` becomes the PC's LAN address. If approval is refused, it stays off.
  Turning it off removes both rules (one more approval) and returns to `127.0.0.1`. The dashboard's
  password, sign-in lockout and private-network allow-list still apply on top.
- **Keep awake while plugged in (on by default, owner).** A dedicated thread holds
  `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)` only while `GetSystemPowerStatus`
  reports mains power, re-checked every 60 s. The screen may still turn off. Closing a laptop lid still
  follows the lid setting in Windows; the guide says so.
- **Start when I sign in.** Writes or deletes the `Run` value, and clears a "disabled" mark in
  `StartupApproved\Run` only when the person ticks it here (an explicit choice).
- **Check for updates (on by default).** At start and every 24 h: `GET
  https://api.github.com/repos/<owner>/<repo>/releases/latest` (10 s timeout, no cookies, no
  identifiers). If its version is newer, the menu shows "Update available: 0.3.1". Clicking opens the
  release page only if its URL starts with `https://github.com/<owner>/<repo>/releases/`. The repository
  is baked into the build; nothing from the response is executed or downloaded.

## 7. Security

### 7.1 What we defend against

| Threat | Example | In scope |
|---|---|---|
| Websites the person visits | a page POSTs to `http://127.0.0.1:8765/...` (CSRF) or uses DNS rebinding to read it | yes |
| Other devices on the same network | café or hotel Wi-Fi | yes |
| Other Windows accounts on the PC | a shared family computer | yes |
| Hostile job postings | text written to steer the AI, HTML/script in descriptions | yes (already handled; kept) |
| Tampered or substituted installer | a modified copy passed around | partly: checksum + build provenance; signing later |
| Supply chain | a compromised dependency or CI action | yes: hash-pinned dependencies, SHA-pinned actions |
| Secrets leaking by accident | someone zips their data folder to "send logs" | yes |
| Malware already running as the person, or an administrator | | no: it can read anything the person can |

### 7.2 Controls (new in this version unless noted)

1. **Loopback by default.** The engine binds `127.0.0.1` unless phone access is on.
2. **Host-header allow-list (DNS rebinding).** Requests are refused unless `Host` is `localhost`,
   `127.0.0.1`, `[::1]`, an IP literal, or the host of `dashboard.public_url`. Rebinding needs a domain
   name, so this blocks it.
3. **Origin check (CSRF).** `POST`/`PUT`/`PATCH`/`DELETE` with an `Origin` (or, failing that, `Referer`)
   header from a different host:port are refused with 403. This covers the one gap `SameSite=Lax`
   leaves: another web server on `localhost` counts as the same site.
4. **Password always set** on desktop builds; with an empty password the dashboard now admits only
   loopback clients (it used to admit anyone allowed by the network list).
5. **Existing, kept:** hashed session tokens, `HttpOnly`/`SameSite=Lax` cookie, sign-in lockout with
   doubling delay, optional TOTP, private-network allow-list, `X-Frame-Options: DENY`, `nosniff`,
   `no-store`, posting text wrapped as untrusted data in prompts, the truth gate, the filler never
   submitting, never solving CAPTCHAs, never answering EEO questions.
6. **Child processes.** Every `subprocess` call uses `CREATE_NO_WINDOW` on Windows (no console
   flashes, no stray windows a person might close). Prompts and posting text go only through stdin.
   If an AI command-line tool resolves to a `.cmd`/`.bat` shim (npm installs), arguments that
   `cmd.exe` could reinterpret (quotes, `& | < > ^ %`) are moved into stdin; a call whose arguments are
   still unsafe is refused rather than run.
7. **Secrets at rest (7.4).**
8. **Elevation only on request.** The app never runs elevated. The only UAC prompt is the firewall
   change for phone access, done with `powershell -EncodedCommand` (no string-built command lines).
9. **No auto-execution of downloads.** Update checks only inform.
10. **Logs** stay local; no telemetry, no crash upload.

### 7.3 Build and release integrity

- Dependencies are locked with hashes for Windows/Python 3.12 (`packaging/windows/requirements.lock`)
  and installed with `pip --require-hashes`.
- GitHub Actions are pinned to full commit SHAs; the workflow has `contents: read` except the release
  job (`contents: write`, `attestations: write`, `id-token: write`).
- PyInstaller `--onedir` without UPX (UPX and one-file self-extraction both raise antivirus false
  positives). Inno Setup 6 for the installer.
- Each release publishes the installer, `SHA256SUMS.txt`, and a GitHub build-provenance attestation
  (`gh attestation verify Headstart-Setup-….exe -R <owner>/<repo>` proves which workflow run built it).
- The public repository is generated by a publishing script (kept outside it) from an allow-list and refuses to finish
  if the owner's name, contact details, employers, answers or settings secrets appear anywhere in it,
  or any five-word run from their career bank or search description, an area name, or two of their
  salary figures together. The tests use an invented person (`tests/se_preset.py`, `tests/conftest.py`).

### 7.4 Secrets at rest

On Windows, values at these paths in `config.yaml` are stored as `dpapi:v1:<base64>`, encrypted with the
person's Windows login (DPAPI, `CRYPTPROTECT_UI_FORBIDDEN`, fixed application entropy):
`ai.api_key`, `dashboard.password`, `dashboard.totp_secret`, `notify.ntfy.token`, `notify.ntfy.topic`,
`radar.imap.password`, `equity.alphavantage_key`. A copied file is useless on another PC or account; if a
value cannot be decrypted it reads as blank and Setup asks for it again. The Mac app seals the same
values with a key kept in the login Keychain (see `docs/mac-app-design.md`).

### 7.5 Known limitations, stated plainly

- **Unsigned.** SmartScreen warns, and some antivirus products flag unsigned Python-built programs.
  The checksum and provenance prove the file is the published one; they do not stop the warning.
  Signing (Microsoft Artifact Signing) can be added to the release job later without other changes.
- **Phone access uses plain HTTP on the home network.** Someone on the same Wi-Fi who can capture
  traffic could see the dashboard password when it is typed. The guide recommends Tailscale (encrypted)
  for phone access; the existing `ssl_certfile`/`ssl_keyfile` settings accept a `tailscale cert`.
- **Push notifications** go through the public ntfy.sh server to a random 96-bit topic. Anyone who
  learns the topic can read the pushes (job titles and dashboard links, never documents). An ntfy access
  token can be set in Setup.
- **Edge removed.** PDFs and form prefill drive Microsoft Edge, which every Windows 10/11 PC has. In the
  European Economic Area Edge can be uninstalled; then install Google Chrome and set
  `apply.browser_channel: chrome` in `config.yaml`. `headstart-cli doctor` reports which browser it
  tried and whether it started.
- **Sleep.** A laptop on battery, or with its lid closed, sleeps and catches up on wake.

## 8. Build, test and release

- `packaging/windows/headstart.spec` (PyInstaller), `packaging/windows/headstart.iss` (Inno Setup),
  `.github/workflows/windows.yml`.
- `packaging/windows/build.ps1` builds (stamp → PyInstaller → Inno Setup → `SHA256SUMS.txt`);
  `packaging/windows/test-install.ps1` checks an installer end to end. Python packages come only from
  hash-locked files; `build-tools.lock` (setuptools) is installed first so the one source-only package
  (proxy-tools, a pywebview dependency) builds with `--no-build-isolation` and nothing unhashed is fetched.
- Both exes run in Python's UTF-8 mode (`X utf8` in the spec), so file and pipe text defaults to UTF-8
  rather than the Windows code page.
- Every push and pull request: pytest on Windows (Python 3.12, Edge as the test browser) and on Ubuntu;
  PowerShell scripts parsed by Windows PowerShell 5.1; build; then `test-install.ps1` on the clean
  runner: silent install; files, Start-menu shortcut, the exact `Run` value and the uninstall entry;
  `Headstart.exe --engine --smoke` against a scratch data folder (`/health` is this engine, bundled
  templates and static files are served, UTF-8 mode is on, `runtime.json` is cleaned up);
  `headstart-cli doctor`; the tray app started with `--background` brings up a healthy engine; a silent
  reinstall over the running copy quits it and starts it again with a new engine; `--quit` ends both
  processes; a silent uninstall removes the program, shortcut, `Run` value and uninstall entry and keeps
  the data folder. The installer is kept as a build artifact for 14 days.
- A tag `v*` additionally publishes a draft GitHub Release with the installer, `SHA256SUMS.txt` and
  the attestation. The owner reviews the draft and publishes it.
- Before the first release: a person runs `docs/windows-test-checklist.md` on a real Windows 10 or 11
  PC (**owner**: GitHub builds + a real PC).

## 9. Mac

The Mac app is a separate native shell around the same engine (`docs/mac-app-design.md`). The tray, window,
installer, DPAPI secrets and firewall switch here are Windows-only; everything under `headstart/` outside
`headstart/desktop/` is shared.
