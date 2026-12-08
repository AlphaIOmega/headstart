# Backing up and restoring Headstart

## What a backup is

`headstart backup` (and the nightly backup, if `ops.backup_time` is set) writes one `.tar.gz` archive to
`ops.backup_dir` (default: `<data folder>/backups`). It holds:

| Inside | What it is |
| - | - |
| `manifest.json` | Format version, when it was made, the data folder it came from, every file with its size and SHA-256, the database's integrity-check result and row counts, and which secrets were left out |
| `data/headstart.db` | A consistent snapshot of the database (SQLite's backup API: only committed work, write-ahead log included) |
| `config/` | Settings, career bank (`profile.yaml`), standard answers, companies |
| `data/packets/`, `data/portfolio/` | Files built for each packet version. They can also be rebuilt from the database |

The archive is created readable by your user only (0600) and written to a hidden partial file first, then
renamed, so a half-written archive never looks like a backup.

## What a backup exposes

Anyone with the file can read your career facts, every role and application, packet text and files, form
answers and contact details. Treat archives like other private documents.

Secrets are machine-bound:

* A secret stored in plain text in `config.yaml` (source installs on macOS and Linux) is **left out** of the
  archive: AI API key, dashboard password and two-step code, phone (ntfy) topic and token, mailbox password,
  market-data key. The manifest lists which ones.
* A secret sealed to this computer (Windows app: DPAPI; Mac app: the Keychain key) is kept. It is unreadable on
  any other computer or account, where it reads as blank and Setup asks for it again.

A copied data folder (instead of an archive) carries the same private data, plus any secret your settings
file keeps in plain text.

## Restoring

Restoring works from a terminal; the dashboard does not need to open.

```
headstart service stop            # or quit the app
headstart restore --list          # backups, with how many roles and packet versions each holds
headstart restore <archive>       # add --with-config to put back settings and career bank too
```

What happens:

1. The archive is unpacked into a staging folder next to your data. Unsafe paths, links, unexpected entries,
   anything over 4 GB, and any file whose checksum does not match the manifest are refused.
2. The staged database must pass SQLite's integrity check and contain Headstart's tables.
3. Your current database, packets and portfolio (and config, with `--with-config`) are moved aside into
   `restore-previous-<time>/`, next to your data folder.
4. The staged files are moved into place. The database opens (migrations for an older archive run here),
   stored file paths are pointed at this data folder (so a restore into a different folder or computer
   works), and every dashboard sign-in that came with the archive is cleared.

If anything fails in steps 1–2, nothing changes. If anything fails in steps 3–4, your previous data is moved
back. If the computer stops in the middle, the next start of Headstart (or `headstart restore --recover`)
moves it back before anything opens the database.

After a restore:

* `headstart restore --undo` puts back the data the restore replaced.
* On a new computer, enter the secrets listed by the restore in Settings → AI and Settings → Your phone.
* Packet files missing from the archive are rebuilt the first time you open or download them.

Archives made before this format (no `manifest.json`) still restore; they get the integrity check, without
checksums.
