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
    from . import backup as _b
    return _b.backup_dir(cfg)


def backup(cfg: Config) -> Path:
    """One archive with a manifest: see backup.py for the format and what it exposes."""
    from . import backup as _b
    return _b.make(cfg)


def list_backups(cfg: Config) -> list[dict]:
    from . import backup as _b
    return _b.list_all(cfg)


def restore(archive: Path, cfg: Config, with_config: bool = False) -> list[str]:
    """Put a backup back (staged and recoverable: see backup.py). The daemon must be stopped first.
    Returns what was restored; raises backup.RestoreError with a plain reason if it could not."""
    from . import backup as _b
    return _b.restore(archive, cfg, with_config=with_config)["restored"]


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
                    tags=["rotating_light"], kind="alert", now=True)
        state["alerted"] = time.time()
        msg = f"stale for {mins} min, alerted"
    elif not stale and state.get("alerted"):
        db.init(cfg.db_path)
        notify.send(cfg, f"{notify._app(cfg)} is running again", "Heartbeat is back.", priority=3, tags=["white_check_mark"],
                    kind="alert", now=True)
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
