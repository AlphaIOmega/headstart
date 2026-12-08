# What Headstart stores, sends and keeps

Headstart runs on your computer. Everything below lives in its data folder (`data/`) and settings folder
(`config/`) unless a row says it is sent somewhere. Each optional flow has an off switch.

## Stored on this computer

| What | Where | Kept until |
| - | - | - |
| Career bank: identity, contact details, experience, skills, education, positioning | `config/profile.yaml` | you edit it |
| Standard answers (work authorization, salary, how you heard) and saved free-text answers | `config/answers.yaml`, `answer_library` table | you edit or delete them |
| Settings, including secrets (AI key, dashboard password, push topic and token, mailbox password) | `config/config.yaml`, owner-only (0600). Windows app: secrets sealed with DPAPI; Mac app: sealed with a Keychain key; source install: plain text in that private file | you change them |
| Roles found, scores, decisions, outcomes, history | `jobs`, `events`, `approvals` tables in `data/headstart.db` | you delete the data folder |
| Packet versions (resume, letter, answers) and their files | `packets` table, `data/packets/` | you delete them |
| Raw text of imported resumes, letters, a LinkedIn export | `kv` (`setup:sources`, `setup:linkedin`) | **you remove it**: Setup → Your history (each item), or System → Access and data → Remove imported text. Your saved career bank stays |
| Mail matched to an application (sender, subject, up to 1,500 characters) | `emails` table | you dismiss or delete the role |
| Prefill runs: which fields, kinds and counts; never the values typed | `prefill_runs` table | you delete the role |
| Push history and delivery attempts | `notifications`, `outbox` tables | kept as history |
| Dashboard sign-ins: a hash of each browser's token, device kind, whether it was this computer, times | `kv` (`session:…`) | sign-out, expiry (30 days, 14 idle), a password change, a restore |
| Log | `data/headstart.log`, rotated at `ops.log_max_mb` | rotation |
| Backups | `ops.backup_dir` (default `data/backups/`), owner-only; see `docs/recovery.md` | the newest `ops.backup_keep` are kept |

## Sent off this computer

| Flow | What is sent | To | Off switch |
| - | - | - | - |
| AI | For each role: career bank, job description, the draft being checked; form questions with your standard answers; for mail sorting, a matched message's subject and opening lines. Never your dashboard password, push topic or mailbox password | The provider you connect (its own privacy terms apply). A model on this computer sends nothing | Setup → AI (no AI until one is connected) |
| Phone pushes | Role title, company, fit score, a link to the dashboard, short status alerts. Never resume, answers or contact details | The ntfy server (`notify.ntfy.server`, default ntfy.sh). Anyone who knows the topic can read it; a token makes it private on your own server | Setup → Your phone: leave the topic blank |
| Mailbox (Reply Radar) | Nothing is sent; mail is read over IMAP (read-only: nothing marked, moved or sent). Matched messages may go to the AI as above | Your mail provider (reading) | Setup → Extras |
| Job boards and company pages | Requests for public listings | Each board | Sources |
| Prefill | Your contact details and (on supported forms) answers, typed into the employer's form in a browser on this computer, only after you press Fill | The employer's site you opened | You choose per application; files are a separate tick |
| Diagnostics | Only what you send yourself. The bundle holds versions, settings with secrets blanked, health counts and the recent log with names, emails, phone numbers, keys and tokens replaced. No career bank, packet, answer, job text or mail | Whoever you send it to | It is made only when you ask (System → Access and data, or `headstart diagnostics`) |

## Who can open the dashboard

* **Default: this computer only.** The dashboard listens on 127.0.0.1. Turning phone pushes on does not change
  this; pushes reach your phone without the phone being able to open anything.
* **Remote access** needs three things in `config.yaml`: `dashboard.host: 0.0.0.0`, a dashboard password, and
  `dashboard.remote`:
  * `tailscale` (supported): only Tailscale addresses (100.64.0.0/10, fd7a:115c:a1e0::/48), so only your own
    devices on your private network, encrypted end to end.
  * `lan`: the private ranges in `dashboard.allowed_networks` (home Wi-Fi). Not encrypted unless you add
    `dashboard.ssl_certfile`.
  Without a password the dashboard stays on 127.0.0.1 and says why.
* **What another device may do**: read every page except Setup and diagnostics, and sort: skip, record an
  outcome, sort replies and suggestions, snooze or stop a follow-up, sign itself out, turn remote access off.
  Approving, editing, prefill, Setup, settings, backups and diagnostics are only on the computer running
  Headstart.
* **Sign-ins** are listed in System → Access and data, each with Sign out, plus Sign out every other browser.
* **Back to this computer only**: System → Access and data → Turn remote access off (also from the phone). The
  dashboard stops answering other devices at once, their sign-ins end, and it listens on 127.0.0.1 from its next
  start.

### Migration from 0.4

Before 0.5 a source install listened on every network address by default (`0.0.0.0`). Now:

* A settings file that does not set `dashboard.host` listens on 127.0.0.1. If you opened the dashboard from your
  phone before, set `dashboard.host: 0.0.0.0` and `dashboard.remote: tailscale` (or `lan`) to keep doing so.
* A settings file that sets a network host on purpose and has a password keeps working, read as `remote: lan`.
* The desktop apps already listened on 127.0.0.1 unless you turned phone access on; that switch is unchanged.

## Limits on what Headstart reads

* Request bodies: 2 MB, except Setup → Your history uploads (205 MB). A larger request is refused before it is
  read, with a message saying what to do.
* Documents: 15 MB each; a PDF of more than 300 pages, or a .docx that would expand past 100 MB or hold more than
  5,000 parts, is refused without being opened.
* LinkedIn export: 200 MB, at most 5,000 entries; each table read is at most 15 MB.
* Restoring a backup: at most 50,000 entries and 4 GB unpacked, only known paths.

## Secrets after an upgrade or a move

* Same computer, same account: sealed and plain secrets are read as before.
* Another computer or account, or a restore there: a sealed secret cannot be read. The dashboard says which one
  ("Your AI key was saved on another computer…") and links to where to enter it again. Backups leave plain-text
  secrets out entirely (`docs/recovery.md`).
