# Headstart

Headstart is a job-search helper that runs on your own computer. It watches the job boards of
companies you choose, tells your phone within minutes when a role you want is posted, drafts a
resume and cover letter for it from facts you have confirmed, and fills in the application form
for you to read and submit.

The point is speed. Most applications arrive in the first day or two; Headstart gets yours ready
while the posting is still new.

## What it will never do

- **Submit an application.** It fills the form in and stops. You read it and you press Submit.
- **Create accounts, sign in anywhere, or solve a CAPTCHA** on your behalf.
- **Answer questions about gender, race, age, disability or veteran status.**
- **Read LinkedIn, Indeed or Glassdoor for you.** Those sites forbid it. You hand over your own
  LinkedIn profile as a file, and you add roles you find there by pasting their link.
- **Invent a fact about you.** Every drafted line has to point at something in your "career bank",
  the list of facts you check during setup. A number, tool or job title that is not there is held
  back for you to look at, and the application cannot be prefilled until you have.
- **Send your documents anywhere except to the AI you connect.** Everything else stays on your
  computer.

## What you need

- A Windows 10 or 11, Mac or Linux computer that stays on (a laptop that sleeps will miss postings
  while it sleeps). The Windows and Mac apps need nothing else installed; each is built and checked
  automatically on clean machines for every release. On Linux you need Python 3.11 or newer, from
  <https://www.python.org/downloads/>; the Linux script has not been run yet, so expect to nudge
  something there.
- One AI to do the reading and writing. Any of these works; setup walks you through each:
  - a **Claude subscription** (through the Claude Code app), tested;
  - a **Claude, OpenAI or Gemini API key** (pay per use, usually cents per role);
  - a **model on your own computer** through Ollama or LM Studio (free and private; small models
    draft poorly);
  - a **ChatGPT subscription** (through OpenAI's Codex tool) or a **Google account** (through the
    Gemini tool). These two were built from documentation and have not been tested.

  Only the Claude subscription has been run against the real service. The others have been tested
  against stand-ins that behave as each provider's documentation describes. The last step of setup
  runs a real trial on whatever you connect, so you will know before you rely on it.
- A phone with the free **ntfy** app for the notifications.

## Install on Windows (the app)

1. From the project's **Releases** page on GitHub (on the right of the project's front page), download
   `Headstart-Setup-<version>.exe`. Not the green **Code → Download ZIP** button: that is the source
   code, which installs with scripts and opens Headstart in your web browser instead of its own window.
2. Optional, but it proves the file is the real one: open PowerShell and run
   `Get-FileHash $HOME\Downloads\Headstart-Setup-<version>.exe`. The long number it prints must
   match the one on the release page.
3. Run it. The installer is not code-signed yet, so Windows SmartScreen may say it "protected your
   PC". Choose **More info**, then **Run anyway**. No administrator password is needed.
4. Headstart opens in its own window and walks you through setup.

Closing the window keeps Headstart running in the tray (the small icons by the clock; you may need
the **^** arrow to see it). Right-click the icon for its menu, including **Quit Headstart**. It
starts by itself when you sign in to Windows; switch that off from the same menu.

From the tray menu you can also:

- **Phone access.** Off at first, so only this PC can open Headstart. Turn it on to open the
  dashboard from your phone on your home Wi-Fi. Windows asks for administrator approval each time
  you switch it on or off, because it changes the firewall: open on private networks only, shut on
  public Wi-Fi. Away from home, use a
  private network such as Tailscale.
- **Keep this PC awake while plugged in.** On by default. On battery Windows sleeps as usual, and a
  sleeping PC misses new postings. Closing a laptop's lid usually sleeps it regardless; to keep it
  working with the lid shut, change "When I close the lid" in Windows' power settings.
- **Updates.** Headstart checks GitHub once a day and tells you when a new version is out. It never
  downloads or installs anything itself: you download the new installer and run it, and your data
  carries over.

Your data stays on your PC, in `%LOCALAPPDATA%\Headstart`. Uninstalling (Settings → Apps) asks
whether to delete it too; the answer defaults to No.

## Install on a Mac (the app)

Needs macOS 13.5 (Ventura) or newer, on an Apple silicon or Intel Mac.

1. Check which kind of Mac you have: Apple menu → **About This Mac**. If it lists a **Chip** called
   Apple M1, M2 or later, you want the **apple-silicon** download; if it lists an Intel
   **Processor**, the **intel** one.
2. From the project's **Releases** page on GitHub, download `Headstart-<version>-apple-silicon.dmg`
   or `Headstart-<version>-intel.dmg`. Not the green **Code → Download ZIP** button: that is the
   source code.
3. Optional, but it proves the file is the real one: open Terminal and run
   `shasum -a 256 ~/Downloads/Headstart-*.dmg`. The long number it prints must match the line for
   your file in `SHA256SUMS.txt` on the release page.
4. Open the disk image and drag **Headstart** onto **Applications**. Always open it from
   Applications: started from the disk image or Downloads, it asks you to move it first.
5. Open Headstart. It is not signed with an Apple Developer ID yet, so macOS says it cannot check it
   for malicious software. This is expected, and you do it once per new version:
   - **macOS 15 or newer:** click **Done**. Open System Settings → **Privacy & Security**, scroll down
     to the message about Headstart and click **Open Anyway**, then confirm with your Mac password.
   - **macOS 13.5 or 14:** Control-click (or right-click) Headstart in Applications, choose **Open**,
     then **Open** again.
6. Headstart opens in its own window and walks you through setup. macOS adds it to your Login
   Items so it starts when you log in, and asks once whether it may send notifications.

Headstart lives in the menu bar at the top of the screen (a binoculars icon); there is no Dock icon.
Closing the window keeps it running there. Click the icon for its menu, including **Quit
Headstart**, **Start at login** and **Uninstall Headstart…**.

From that menu you can also:

- **Phone access.** Off at first, so only this Mac can open Headstart. Turn it on to open the
  dashboard from your phone on your home Wi-Fi. If the macOS firewall is on, macOS asks once whether
  headstart-engine may accept incoming connections: click **Allow**. Away from home, use a private
  network such as Tailscale.
- **Keep awake while plugged in.** On by default. On battery your Mac sleeps as usual, and a sleeping
  Mac misses new postings. Closing a laptop's lid sleeps it regardless, unless it is plugged in and
  using an external display.
- **Check for updates.** Headstart checks GitHub once a day and tells you when a new version is out.
  It never downloads or installs anything itself: you download the new disk image, quit Headstart,
  drag the new one into Applications (Replace), and your data carries over.

Your data stays on your Mac, in `~/Library/Application Support/Headstart`. Saved passwords and keys
in it are locked with a key kept in your login Keychain, so a copy of the folder on its own reveals
none of them. **Uninstall Headstart…** in the menu moves the app to the Trash and asks whether to
remove your data too; that box starts unticked.

## Install on Linux (or Mac or Windows from source)

Unzip the folder somewhere it can stay (not Downloads), open a terminal in it, and paste one line.

**Linux or Mac from source** (most Mac users want the app above instead)

```bash
./setup.sh
```

**Windows from source** (most people want the app above instead): double-click `setup.cmd` in the
folder. It needs no change to PowerShell's settings and no administrator rights. Headstart then runs
in the background and you use it in your web browser; there is no tray icon or window of its own.

The script makes a private Python environment in the folder, downloads Chromium (used to build
PDFs and fill in forms), sets Headstart up to start when you log in, and opens the setup page in
your browser. It prints a dashboard password; keep it, you need it to open Headstart from your
phone.

## Setup takes about fifteen minutes

1. **You.** Name, contact details, your LinkedIn address, and a sentence on what you want.
2. **AI connection.** Pick one, test it, choose which model does what.
3. **Your history.** Save your LinkedIn profile as a PDF (LinkedIn → your profile → Resources →
   Save to PDF) and upload it, with any resumes and cover letters you have. LinkedIn's full data
   export (.zip) is read too, without any AI.
4. **Check the facts.** The AI's reading of your documents, line by line. Fix what is wrong and
   delete what you would not put on a resume. Nothing is saved until you say so.
5. **What you want.** Job titles, places, pay. The AI proposes; you decide.
6. **Form answers.** Work authorization, start date and the like. Blank ones are never guessed.
7. **Companies.** Suggestions from the AI, or add your own.
8. **Your phone.** Subscribe to your private topic in ntfy and send a test push.
9. **Extras.** Optional pages: reply tracking from your mailbox, equity calculators, and so on.
10. **Try it.** One made-up posting goes through scoring, drafting and fact-checking on your AI.

You can reopen any step later from **More → Setup**.

## Good to know

- **Which companies it can watch.** Headstart reads job boards run on Greenhouse, Lever, Ashby,
  Workday, SmartRecruiters, Rippling, BambooHR, Workable, iCIMS career sites and UKG, and many
  plain careers pages. Some large employers use systems it cannot read or that refuse automated
  visitors; those are listed under More → Careers pages for you to check yourself, and it never
  tries to get around a site that says no.
- **United States only.** Location matching understands US cities, states and "remote in the US".
- **Opening it from your phone.** At home, use the address shown in setup. Away from home, put the
  computer and phone on a private network such as Tailscale. Do not expose Headstart to the open
  internet.
- **Cost.** A subscription has no per-use charge but has usage limits; Headstart pauses and
  retries when it reaches one. With an API key, enter the provider's prices in setup and set a
  daily cap.
- **Fit scores are a model's opinion.** They decide what gets drafted, not what you should apply
  to. Read the gaps listed on each role.
- **Equity calculators show ranges, not predictions,** and nothing in Headstart is financial
  advice.

## Everyday commands

Run these in the Headstart folder (`.venv\Scripts\python -m headstart …` on Windows from source).
With the Windows app, the same tool is `headstart-cli.exe` in
`%LOCALAPPDATA%\Programs\Headstart`; `headstart-cli doctor` is the one you will want if something
seems wrong. With the Mac app, it is
`/Applications/Headstart.app/Contents/Resources/engine/headstart-engine` (the first time, macOS asks
whether it may use the Headstart key in your Keychain: **Always Allow** is fine). With either app,
start, stop and restart from the tray or menu-bar menu instead of `service`.

```
.venv/bin/headstart doctor            check that everything is working
.venv/bin/headstart setup             open the browser setup again
.venv/bin/headstart service status    is it running in the background?
.venv/bin/headstart service restart   restart it
.venv/bin/headstart backup            save your data to one file
.venv/bin/headstart share             make a clean copy to give to someone else
```

Your data lives in two folders: `config/` (settings, career bank, answers) and `data/`
(database, drafted documents, logs), inside the Headstart folder, or inside
`%LOCALAPPDATA%\Headstart` with the Windows app and `~/Library/Application Support/Headstart` with the
Mac app. Back those up; delete them to start over.

## Passing it on

`headstart share` builds a zip of the program with none of your settings, documents or data, then
checks the zip for your name, contact details, employers and every secret in your settings, and
refuses to finish if it finds any.

## License

MIT: use, change and share it freely; see [LICENSE](LICENSE). It comes with no warranty.
