"""Backups you can trust, and a restore that can be undone.

Archive (format 2): a .tar.gz holding
  manifest.json          format, version, when, where the data lived, every file with size and SHA-256, the
                         database's integrity result and row counts, and which secrets were left out
  data/headstart.db      a consistent snapshot (SQLite's backup API: committed work only, WAL included)
  config/*               settings, career bank, answers. Secrets are machine-bound: a value sealed to this
                         computer (Windows DPAPI, the Mac app's Keychain key) is kept, because it is unreadable
                         anywhere else; a secret stored in plain text is left out, so the archive never carries a
                         usable API key, password or phone topic. After a restore on another computer you enter
                         them again (Settings → AI, Settings → Your phone).
  data/packets, data/portfolio   the files built for each packet version (they can also be rebuilt)
The archive is written to a hidden partial file created owner-only (0600), flushed, then renamed into place, so
a half-written backup never looks like a real one.

What an archive exposes: your career facts, every job and application, packet text and files, answers, and
contact details, in readable form. Keep archives where you keep other private documents. A copied data folder
exposes the same, plus any secret stored in plain text in config.yaml.

Restore (staged, recoverable):
  1. read the archive into a staging folder next to the data, refusing unsafe paths, links, oversized content,
     and (format 2) any file whose checksum does not match the manifest
  2. check the staged database: SQLite integrity check, and the tables Headstart needs
  3. Headstart must be stopped (the caller checks); write a marker, then move the current database, packets,
     portfolio (and config, if asked) aside into restore-previous-<time>/
  4. move the staged files into place, open the database (migrations run), point stored file paths at this
     data folder, and sign out every dashboard session that came with the archive
  5. remove the marker. The previous state stays in restore-previous-<time>/ until you remove it, and
     `headstart restore --undo` puts it back.
Any failure in 3–4 moves the previous state back. A crash in 3–4 leaves the marker; the next start (or
`headstart restore --recover`) finishes the rollback before anything opens the database.
Archives from before format 2 (no manifest) are still read; they get the integrity check but no checksums.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

from . import db
from .config import Config
from .util import now_iso

log = logging.getLogger(__name__)

FORMAT = "headstart-backup"
VERSION = 2
MAX_MEMBERS = 50_000
MAX_BYTES = 4 * 1024 ** 3                 # 4 GB unpacked: far above any real profile
REQUIRED_TABLES = ("jobs", "packets", "events", "kv")
MARKER = "restore-in-progress.json"


class RestoreError(Exception):
    """The archive cannot be restored. Nothing was changed (or everything was put back)."""


# ---- writing ----------------------------------------------------------------------------------------------------

def backup_dir(cfg: Config) -> Path:
    d = Path(os.path.expanduser(cfg["ops"]["backup_dir"])) if cfg["ops"].get("backup_dir") else cfg.data_dir / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _scrub_config(text: str) -> tuple[str, list[str]]:
    """config.yaml for the archive: secrets stored in plain text are blanked; sealed ones are kept."""
    from . import secretbox
    data = yaml.safe_load(text) or {}
    dropped = []
    for path in secretbox.SECRET_PATHS:
        node = data
        for k in path[:-1]:
            node = node.get(k) if isinstance(node, dict) else None
            if node is None:
                break
        if isinstance(node, dict) and isinstance(node.get(path[-1]), str) and node[path[-1]] \
                and not node[path[-1]].startswith(secretbox.PREFIXES):
            node[path[-1]] = ""
            dropped.append(".".join(path))
    return (yaml.safe_dump(data, sort_keys=False, allow_unicode=True) if dropped else text), dropped


def _db_facts(path: Path) -> dict:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        integrity = c.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        counts = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("jobs", "packets", "approvals", "events", "answer_library") if t in tables}
        return {"integrity": integrity, "tables": sorted(tables), "counts": counts}
    finally:
        c.close()


def make(cfg: Config) -> Path:
    """Write one archive and return its path."""
    from . import __version__
    dest = backup_dir(cfg)
    name = f"headstart-{datetime.now():%Y%m%d-%H%M%S}.tar.gz"
    files: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        snap = t / "headstart.db"
        src = sqlite3.connect(str(cfg.db_path))
        dst = sqlite3.connect(str(snap))
        try:
            with dst:
                src.backup(dst)                  # a consistent view: committed work, WAL included
        finally:
            src.close()
            dst.close()
        facts = _db_facts(snap)
        if facts["integrity"] != "ok":
            raise RuntimeError(f"the database snapshot failed its integrity check ({facts['integrity']})")
        entries = [(snap, "data/headstart.db")]
        dropped: list[str] = []
        cdir = cfg.root / "config"
        if cdir.exists():
            for f in sorted(cdir.iterdir()):
                if not f.is_file() or f.name.endswith((".tmp", ".bak")):
                    continue
                if f.name == "config.yaml":
                    text, dropped = _scrub_config(f.read_text(encoding="utf-8"))
                    scrubbed = t / "config.yaml"
                    scrubbed.write_text(text, encoding="utf-8")
                    entries.append((scrubbed, "config/config.yaml"))
                else:
                    entries.append((f, f"config/{f.name}"))
        for sub in ("packets", "portfolio"):
            root = cfg.data_dir / sub
            if root.exists():
                for f in sorted(root.rglob("*")):
                    if f.is_file() and not f.is_symlink():
                        entries.append((f, f"data/{sub}/{f.relative_to(root).as_posix()}"))
        for path, arc in entries:
            files.append({"path": arc, "bytes": path.stat().st_size, "sha256": _sha(path)})
        manifest = {"format": FORMAT, "version": VERSION, "created_at": now_iso(), "app_version": __version__,
                    "data_root": str(cfg.data_dir), "database": facts, "files": files,
                    "secrets_left_out": dropped,
                    "secrets_note": "Secrets sealed to the computer that made this backup are inside but only "
                                    "readable there; secrets stored in plain text were left out."}
        mpath = t / "manifest.json"
        mpath.write_text(json.dumps(manifest, indent=1), encoding="utf-8")

        partial = dest / f".{name}.partial"
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # private before a byte is written
        try:
            with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
                tar.add(mpath, arcname="manifest.json")
                for path, arc in entries:
                    tar.add(path, arcname=arc, recursive=False)
            with open(partial, "rb+") as f:
                os.fsync(f.fileno())
            out = dest / name
            os.replace(partial, out)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
    try:
        os.chmod(out, 0o600)
    except OSError:
        pass
    keep = int(cfg["ops"].get("backup_keep", 14))
    olds = sorted(dest.glob("headstart-*.tar.gz"))
    for old in olds[:-keep] if keep > 0 else []:
        old.unlink(missing_ok=True)
    try:
        db.kv_set("last_backup", {"at": now_iso(), "path": str(out), "bytes": out.stat().st_size,
                                  "counts": facts["counts"], "secrets_left_out": dropped})
    except sqlite3.OperationalError as e:      # the archive is complete; only the "last backup" note waits
        log.warning("backup written, but its time could not be recorded yet: %s", e)
    return out


def read_manifest(archive: Path) -> dict | None:
    """The archive's manifest, or None for an archive from before format 2 (or one that cannot be read)."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            m = tar.getmember("manifest.json")
            f = tar.extractfile(m)
            return json.loads(f.read(1 << 22)) if f else None
    except (KeyError, tarfile.TarError, OSError, ValueError, EOFError):
        return None


def describe(archive: Path) -> dict:
    """For the Backups list: name, size, time, and what is inside (from the manifest when there is one)."""
    st = archive.stat()
    m = read_manifest(archive) or {}
    counts = (m.get("database") or {}).get("counts") or {}
    return {"path": str(archive), "name": archive.name, "bytes": st.st_size,
            "at": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="minutes"),
            "format": m.get("version", 1), "jobs": counts.get("jobs"), "packets": counts.get("packets"),
            "files": len(m.get("files") or []), "secrets_left_out": m.get("secrets_left_out") or []}


def list_all(cfg: Config) -> list[dict]:
    return [describe(p) for p in sorted(backup_dir(cfg).glob("headstart-*.tar.gz"), reverse=True)]


# ---- restoring --------------------------------------------------------------------------------------------------

def _allowed(name: str) -> bool:
    p = Path(name)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        return False
    if name in ("manifest.json", "data/headstart.db"):
        return True
    if p.parts[0] == "config" and len(p.parts) == 2:
        return True
    return len(p.parts) >= 2 and p.parts[0] == "data" and p.parts[1] in ("packets", "portfolio")


def stage(archive: Path, staging: Path) -> dict:
    """Unpack into `staging` and check everything. Returns the manifest (or a minimal one for old archives)."""
    try:
        tar = tarfile.open(archive, "r:gz")
    except (tarfile.TarError, OSError, EOFError) as e:
        raise RestoreError(f"{archive.name} is not a readable backup archive ({type(e).__name__})") from None
    with tar:
        try:
            members = tar.getmembers()
        except (tarfile.TarError, OSError, EOFError) as e:
            raise RestoreError(f"{archive.name} is damaged or incomplete ({type(e).__name__})") from None
        if len(members) > MAX_MEMBERS:
            raise RestoreError(f"{archive.name} has too many entries to be a Headstart backup")
        total = 0
        keep = []
        for m in members:
            if m.isdir():
                continue
            if not m.isfile() or not _allowed(m.name):
                raise RestoreError(f"{archive.name} holds an entry Headstart does not restore: {m.name[:80]}")
            total += m.size
            if total > MAX_BYTES:
                raise RestoreError(f"{archive.name} unpacks to more than {MAX_BYTES // 1024 ** 3} GB")
            keep.append(m)
        try:
            tar.extractall(staging, members=keep, filter="data")
        except (tarfile.TarError, OSError, EOFError) as e:
            raise RestoreError(f"{archive.name} could not be unpacked ({type(e).__name__}: {e})") from None
    mpath = staging / "manifest.json"
    if mpath.exists():
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
        except ValueError:
            raise RestoreError("the archive's manifest is damaged") from None
        if manifest.get("format") != FORMAT or int(manifest.get("version", 0)) > VERSION:
            raise RestoreError("this archive was made by a newer Headstart; update Headstart, then restore it")
        for f in manifest.get("files") or []:
            p = staging / f["path"]
            if not p.exists() or p.stat().st_size != f["bytes"] or _sha(p) != f["sha256"]:
                raise RestoreError(f"{f['path']} in the archive does not match its checksum: the archive is damaged")
    else:
        manifest = {"format": FORMAT, "version": 1, "data_root": None}
    dbf = staging / "data" / "headstart.db"
    if not dbf.exists():
        raise RestoreError("the archive has no database in it")
    try:
        facts = _db_facts(dbf)
    except sqlite3.DatabaseError as e:
        raise RestoreError(f"the database in the archive cannot be opened ({e})") from None
    if facts["integrity"] != "ok":
        raise RestoreError(f"the database in the archive failed its integrity check ({facts['integrity'][:120]})")
    missing = [t for t in REQUIRED_TABLES if t not in facts["tables"]]
    if missing:
        raise RestoreError("the archive's database is not a Headstart database (missing " + ", ".join(missing) + ")")
    manifest["checked"] = facts
    return manifest


def _targets(cfg: Config, with_config: bool) -> list[tuple[Path, str]]:
    """(live path, name in the staging/previous folders) for everything a restore replaces."""
    out = [(cfg.db_path, "data/headstart.db"), (Path(str(cfg.db_path) + "-wal"), "data/headstart.db-wal"),
           (Path(str(cfg.db_path) + "-shm"), "data/headstart.db-shm"),
           (cfg.data_dir / "packets", "data/packets"), (cfg.data_dir / "portfolio", "data/portfolio")]
    if with_config:
        out.append((cfg.root / "config", "config"))
    return out


def _move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))


def _rollback(cfg: Config, info: dict) -> None:
    previous = Path(info["previous"])
    for live, name in _targets(cfg, info.get("with_config", False)):
        kept = previous / name
        if kept.exists():
            if live.is_dir():
                shutil.rmtree(live)
            elif live.exists():
                live.unlink()
            _move(kept, live)
        elif name in info.get("moved_in", []) and live.exists():
            shutil.rmtree(live) if live.is_dir() else live.unlink()
    Path(info["staging"]).exists() and shutil.rmtree(info["staging"], ignore_errors=True)
    shutil.rmtree(previous, ignore_errors=True)


def recover(cfg: Config) -> str | None:
    """A restore that stopped part-way: put the previous state back. Returns what happened, or None."""
    marker = cfg.root / MARKER
    if not marker.exists():
        return None
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
    except ValueError:
        marker.unlink(missing_ok=True)
        return "A damaged restore marker was removed; nothing else was changed."
    if info.get("step") == "done":
        marker.unlink(missing_ok=True)
        return None
    _rollback(cfg, info)
    marker.unlink(missing_ok=True)
    log.warning("an interrupted restore was rolled back")
    return "A restore was interrupted, so your data was put back exactly as it was before it started."


def remap_files(old_root: str, new_root: str) -> int:
    """Point packet file paths under old_root at new_root; returns how many packets changed. Compared in Python,
    not with SQL LIKE: files is stored as JSON, where a Windows path's backslashes are doubled."""
    n = 0
    for row in db.q("SELECT id, files FROM packets WHERE files IS NOT NULL"):
        old_files = row["files"] or {}
        files = {k: (new_root + v[len(old_root):] if isinstance(v, str) and v.startswith(old_root) else v)
                 for k, v in old_files.items()}
        if files != old_files:
            db.update("packets", row["id"], {"files": files})
            n += 1
    return n


def restore(archive: Path, cfg: Config, with_config: bool = False, _fail_after: str | None = None) -> dict:
    """Restore `archive`. Headstart must be stopped (the caller checks). Returns a summary dict:
    {"restored": [...], "previous": path, "remapped": n, "sessions_cleared": n, "secrets_left_out": [...]}.
    Raises RestoreError with a plain reason; in that case the current data is as it was."""
    recover(cfg)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    staging = cfg.root / f".restore-staging-{stamp}"
    previous = cfg.root / f"restore-previous-{stamp}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    os.chmod(staging, 0o700)
    try:
        manifest = stage(Path(archive), staging)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    marker = cfg.root / MARKER
    info = {"staging": str(staging), "previous": str(previous), "with_config": with_config, "step": "moving-aside",
            "moved_in": [], "archive": str(archive), "started_at": now_iso()}
    marker.write_text(json.dumps(info), encoding="utf-8")
    db.close()
    try:
        previous.mkdir(parents=True)
        os.chmod(previous, 0o700)
        for live, name in _targets(cfg, with_config):
            if live.exists():
                _move(live, previous / name)
        if _fail_after == "aside":
            raise RuntimeError("simulated failure after moving the current data aside")
        info["step"] = "activating"
        marker.write_text(json.dumps(info), encoding="utf-8")
        restored = []
        for live, name in _targets(cfg, with_config):
            staged = staging / name
            if staged.exists():
                _move(staged, live)
                info["moved_in"].append(name)
                marker.write_text(json.dumps(info), encoding="utf-8")
                label = {"data/headstart.db": "database", "data/packets": "packets",
                         "data/portfolio": "portfolio", "config": "config"}.get(name)
                if label:
                    restored.append(label)
        if not with_config and not (cfg.root / "config").exists() and (staging / "config").exists():
            _move(staging / "config", cfg.root / "config")          # a fresh install has no config yet
            info["moved_in"].append("config")
            info["with_config"] = True
            marker.write_text(json.dumps(info), encoding="utf-8")
            restored.append("config")
        if _fail_after == "activate":
            raise RuntimeError("simulated failure while activating")
        try:
            os.chmod(cfg.db_path, 0o600)
        except OSError:
            pass
        db.init(cfg.db_path)                                        # migrations for an older archive run here
        remapped = 0
        old_root = manifest.get("data_root")
        if old_root and old_root != str(cfg.data_dir):
            remapped = remap_files(old_root, str(cfg.data_dir))
        sessions = db.changed("DELETE FROM kv WHERE k LIKE 'session:%' OR k IN ('login_lock', 'setup_key')")
        db.event(None, "restored", f"from {Path(archive).name}")
        info["step"] = "done"
        marker.write_text(json.dumps(info), encoding="utf-8")
    except BaseException as e:
        db.close()
        _rollback(cfg, info)
        marker.unlink(missing_ok=True)
        if isinstance(e, RestoreError):
            raise
        raise RestoreError(f"the restore stopped ({e}); your data was put back as it was") from e
    marker.unlink(missing_ok=True)
    shutil.rmtree(staging, ignore_errors=True)
    db.kv_set("last_restore", {"at": now_iso(), "archive": Path(archive).name, "previous": str(previous)})
    return {"restored": restored, "previous": str(previous), "remapped": remapped, "sessions_cleared": sessions,
            "secrets_left_out": manifest.get("secrets_left_out") or [], "format": manifest.get("version", 1)}


def undo(cfg: Config) -> str:
    """Put back the state the most recent restore replaced."""
    prev = sorted(cfg.root.glob("restore-previous-*"))
    if not prev:
        raise RestoreError("there is no earlier state to put back")
    info = {"previous": str(prev[-1]), "staging": str(cfg.root / ".restore-staging-undo"), "with_config":
            (prev[-1] / "config").exists(), "moved_in": []}
    db.close()
    _rollback(cfg, info)
    db.init(cfg.db_path)
    return f"Put back the data from before the restore ({prev[-1].name})."
