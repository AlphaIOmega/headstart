"""The tray app's own small settings (data\\desktop.json). Engine settings stay in config.yaml."""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULTS = {
    "keep_awake": True,          # owner's choice: hold off sleep while plugged in
    "update_check": True,        # ask GitHub once a day whether a newer version is published
    "first_run_done": False,     # desktop defaults written to config.yaml
    "told_about_tray": False,    # the one-time "still running in the tray" balloon
    "latest_seen": "",           # newest version GitHub reported
    "latest_url": "",
    "last_update_check": "",
}


class Prefs:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._data = dict(DEFAULTS)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data.update({k: v for k, v in raw.items() if k in DEFAULTS and type(v) is type(DEFAULTS[k])})
        except FileNotFoundError:
            pass
        except Exception:
            log.warning("desktop.json unreadable; using defaults")

    def __getitem__(self, key: str):
        with self._lock:
            return self._data[key]

    def set(self, **changes) -> None:
        with self._lock:
            for k, v in changes.items():
                if k not in DEFAULTS:
                    raise KeyError(k)
                self._data[k] = v
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
            from ..config import replace_file
            replace_file(tmp, self.path)


def apply_first_run_defaults(cfg, prefs: Prefs) -> list[str]:
    """Once per install: the settings that differ on the Windows app (design section 5). Returns what was
    set. Later runs leave config.yaml as the person (or the tray's switches) left it."""
    if prefs["first_run_done"]:
        return []
    from .. import onboarding
    made = onboarding.ensure_basics(cfg)              # random dashboard password and push topic
    d = cfg["dashboard"]
    changes = {"dashboard": {"host": "127.0.0.1", "public_url": f"http://127.0.0.1:{d.get('port', 8765)}"}}
    if not (cfg.get("apply") or {}).get("browser_channel"):
        changes["apply"] = {"browser_channel": "msedge"}
    onboarding.save_settings(cfg, changes)
    prefs.set(first_run_done=True)
    return made + ["local-only dashboard", "Edge for PDFs and forms"]


def phone_access_on(cfg) -> bool:
    return str(cfg["dashboard"].get("host") or "") not in ("127.0.0.1", "localhost", "::1")


def env_flag(name: str) -> bool:
    return os.environ.get(name, "") in ("1", "true", "yes")
