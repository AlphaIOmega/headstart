"""Keeping Headstart alive on its computer: backups, heartbeat, an outside watchdog, log rotation,
and file permissions."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path

import httpx

from . import db
from .config import Config
from .util import now_iso

log = logging.getLogger(__name__)

SECRET_FILES = ("config/config.yaml", "config/profile.yaml", "config/answers.yaml")


def backup_dir(cfg: Config) -> Path:
    d = Path(os.path.expanduser(cfg["ops"].get("backup_dir") or "")) if cfg["ops"].get("backup_dir") else cfg.data_dir / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def backup(cfg: Config) -> Path:
    """One .tar.gz with a consistent copy of the database, config/, packets and the portfolio."""
    dest = backup_dir(cfg)
    name = f"headstart-{datetime.now():%Y%m%d-%H%M%S}.tar.gz"
    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / "headstart.db"
        src = sqlite3.connect(str(cfg.db_path))
        dst = sqlite3.connect(str(snap))
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        out = dest / name
        with tarfile.open(out, "w:gz") as tar:
            tar.add(snap, arcname="data/headstart.db")
            cdir = cfg.root / "config"
            if cdir.exists():
                for f in sorted(cdir.iterdir()):
                    if f.is_file() and not f.name.endswith(".tmp"):
                        tar.add(f, arcname=f"config/{f.name}")
            for sub in ("packets", "portfolio"):
                p = cfg.data_dir / sub
                if p.exists():
                    tar.add(p, arcname=f"data/{sub}")
    os.chmod(out, 0o600)
    keep = int(cfg["ops"].get("backup_keep", 14))
    olds = sorted(dest.glob("headstart-*.tar.gz"))
    for old in olds[:-keep] if keep > 0 else []:
        old.unlink(missing_ok=True)
    db.kv_set("last_backup", {"at": now_iso(), "path": str(out), "bytes": out.stat().st_size})
    return out


def list_backups(cfg: Config) -> list[dict]:
    return [{"path": str(p), "name": p.name, "bytes": p.stat().st_size,
             "at": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="minutes")}
            for p in sorted(backup_dir(cfg).glob("headstart-*.tar.gz"), reverse=True)]


def restore(archive: Path, cfg: Config, with_config: bool = False) -> list[str]:
    """Put a backup back. The daemon must be stopped first. Returns what was restored."""
    done = []
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(archive, "r:gz") as tar:
        tar.extractall(tmp, filter="data")
        t = Path(tmp)
        if (t / "data/headstart.db").exists():
            for suffix in ("-wal", "-shm"):
                Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)
            shutil.copy2(t / "data/headstart.db", cfg.db_path)
            done.append("database")
        for sub in ("packets", "portfolio"):
            if (t / "data" / sub).exists():
                shutil.copytree(t / "data" / sub, cfg.data_dir / sub, dirs_exist_ok=True)
                done.append(sub)
        if with_config and (t / "config").exists():
            for f in (t / "config").iterdir():
                shutil.copy2(f, cfg.root / "config" / f.name)
            done.append("config")
    return done


# ---- heartbeat and watchdog ------------------------------------------------------------

def heartbeat_file(cfg: Config) -> Path:
    return cfg.data_dir / "heartbeat.json"


def heartbeat(cfg: Config, detail: dict | None = None) -> None:
    heartbeat_file(cfg).write_text(json.dumps({"at": now_iso(), "ts": time.time(), **(detail or {})}))
    url = cfg["ops"].get("healthcheck_url")
    if url:
        last = db.kv_get("healthcheck_ping") or 0
        if time.time() - float(last) > 280:
            try:
                httpx.get(url, timeout=8)
                db.kv_set("healthcheck_ping", time.time())
            except Exception as e:
                log.info("healthcheck ping failed: %s", e)


def watchdog(cfg: Config) -> str:
    """Run by the service every few minutes, apart from the main process. Pushes when it has gone quiet."""
    from . import notify, service
    hb = heartbeat_file(cfg)
    state_f = cfg.data_dir / "watchdog.json"
    state = json.loads(state_f.read_text()) if state_f.exists() else {}
    limit = float(cfg["ops"].get("heartbeat_stale_minutes", 20)) * 60
    age = time.time() - (json.loads(hb.read_text()).get("ts", 0) if hb.exists() else 0)
    stale = age > limit
    msg = "ok"
    if stale and time.time() - state.get("alerted", 0) > 6 * 3600:
        mins = int(age // 60)
        db.init(cfg.db_path)
        notify.send(cfg, f"{notify._app(cfg)} has stopped",
                    f"No heartbeat for {mins} minutes, so no boards are being scanned. "
                    f"On the computer that runs it:  {service.restart_hint()}", priority=5,
                    tags=["rotating_light"], kind="alert")
        state["alerted"] = time.time()
        msg = f"stale for {mins} min, alerted"
    elif not stale and state.get("alerted"):
        db.init(cfg.db_path)
        notify.send(cfg, f"{notify._app(cfg)} is running again", "Heartbeat is back.", priority=3, tags=["white_check_mark"],
                    kind="alert")
        state["alerted"] = 0
        msg = "recovered"
    elif stale:
        msg = "stale, already alerted"
    state["checked"] = time.time()
    state_f.write_text(json.dumps(state))
    return msg


def heartbeat_age_minutes(cfg: Config) -> float | None:
    hb = heartbeat_file(cfg)
    if not hb.exists():
        return None
    return (time.time() - json.loads(hb.read_text()).get("ts", 0)) / 60


# ---- logs and permissions -------------------------------------------------------------

def rotate_logs(cfg: Config) -> bool:
    f = cfg.data_dir / "headstart.log"
    if not f.exists() or f.stat().st_size < float(cfg["ops"].get("log_max_mb", 20)) * 1_000_000:
        return False
    import gzip
    with open(f, "rb") as src, gzip.open(str(f) + ".1.gz", "wb") as dst:
        shutil.copyfileobj(src, dst)
    with open(f, "r+b") as fh:          # truncate in place: the service keeps the file open
        fh.truncate(0)
    return True


def loose_permissions(cfg: Config) -> list[str]:
    out = []
    if os.name == "nt":            # no owner/group/other bits to check; the user profile's own ACLs apply
        return out
    for rel in (*SECRET_FILES, "data/headstart.db"):
        p = cfg.root / rel
        if p.exists() and (p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO)):
            out.append(rel)
    return out


def fix_permissions(cfg: Config) -> list[str]:
    fixed = []
    for rel in loose_permissions(cfg):
        os.chmod(cfg.root / rel, 0o600)
        fixed.append(rel)
    return fixed
