"""The desktop app's own small settings (data/desktop.json) and its first-run defaults. Engine settings stay
in config.yaml. (The Mac app keeps its switches in its own preferences; it uses only first_run_done here.)"""
from __future__ import annotations

import json
import logging
import os
import sys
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


MAC_BROWSERS = (("chrome", "Google Chrome", ("/Applications/Google Chrome.app", "~/Applications/Google Chrome.app")),
                ("msedge", "Microsoft Edge", ("/Applications/Microsoft Edge.app", "~/Applications/Microsoft Edge.app")))
CHANNEL_NAMES = {"msedge": "Microsoft Edge", "chrome": "Google Chrome", "": "Headstart's own Chromium"}


def default_browser_channel(platform: str | None = None, exists=os.path.exists) -> str:
    """The browser PDFs, careers pages and prefill drive. Windows: Edge, which every Windows 10/11 PC has.
    Mac: Google Chrome if installed, else Edge, else "" (Playwright's own Chromium, which the person
    downloads from Setup with one click; Safari cannot be driven)."""
    platform = platform or sys.platform
    if platform == "darwin":
        for channel, _name, places in MAC_BROWSERS:
            if any(exists(os.path.expanduser(p)) for p in places):
                return channel
        return ""
    return "msedge"


def apply_first_run_defaults(cfg, prefs: Prefs) -> list[str]:
    """Once per install: the settings that differ in the desktop apps (design section 5). Returns what was
    set. Later runs leave config.yaml as the person (or the app's switches) left it."""
    if prefs["first_run_done"]:
        return []
    from .. import onboarding
    made = onboarding.ensure_basics(cfg)              # random dashboard password and push topic
    d = cfg["dashboard"]
    changes = {"dashboard": {"host": "127.0.0.1", "public_url": f"http://127.0.0.1:{d.get('port', 8765)}"}}
    made.append("local-only dashboard")
    if not (cfg.get("apply") or {}).get("browser_channel"):
        channel = default_browser_channel()
        if channel:
            changes["apply"] = {"browser_channel": channel}
        made.append(f"{CHANNEL_NAMES[channel]} for PDFs and forms")
    onboarding.save_settings(cfg, changes)
    prefs.set(first_run_done=True)
    return made


def phone_access_on(cfg) -> bool:
    return str(cfg["dashboard"].get("host") or "") not in ("127.0.0.1", "localhost", "::1")


def env_flag(name: str) -> bool:
    return os.environ.get(name, "") in ("1", "true", "yes")
