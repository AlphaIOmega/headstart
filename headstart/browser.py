"""Which browser Headstart drives for PDFs, careers pages and form prefill, and (in the Mac app) the one-click
download of Playwright's own Chromium for a Mac with neither Google Chrome nor Microsoft Edge.

The download runs only when the person clicks the button: it calls the Playwright driver bundled with
Headstart (`install chromium`), which fetches the Chromium build matching this Playwright version from
Playwright's own download host into Headstart's data folder (PLAYWRIGHT_BROWSERS_PATH). Nothing else is ever
downloaded or run.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

NAMES = {"msedge": "Microsoft Edge", "chrome": "Google Chrome", "": "Chromium"}
MAC_APPS = {"chrome": "Google Chrome.app", "msedge": "Microsoft Edge.app"}
INSTALL_TIMEOUT = 30 * 60

_lock = threading.Lock()
_job: dict = {"state": "idle", "error": "", "started": 0.0}


def mac_app() -> bool:
    return sys.platform == "darwin" and os.environ.get("HEADSTART_APP") == "mac"


def browsers_dir() -> Path | None:
    p = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    return Path(p) if p and p != "0" else None


def downloaded() -> bool:
    """Is Playwright's own Chromium (the full browser, which visible prefill needs) in Headstart's folder?"""
    d = browsers_dir()
    if not d or not d.is_dir():
        return False
    return any(p.is_dir() and (p / "INSTALLATION_COMPLETE").exists() for p in d.glob("chromium-*"))


def installed(channel: str, exists=os.path.exists) -> bool | None:
    """Mac: is the named browser in /Applications (or ~/Applications)? None where we cannot tell cheaply."""
    if sys.platform != "darwin" or channel not in MAC_APPS:
        return None
    return any(exists(os.path.join(base, MAC_APPS[channel])) for base in ("/Applications", os.path.expanduser("~/Applications")))


def status(cfg) -> dict:
    """What the System and Setup pages show. `offer` is True when the Mac app has no browser to drive and the
    download button should appear."""
    channel = str((cfg.get("apply") or {}).get("browser_channel") or "")
    with _lock:
        job = dict(_job)
    if channel:
        ok = installed(channel)
        return {"channel": channel, "name": NAMES.get(channel, channel), "ready": ok, "offer": False, "job": job,
                "detail": f"{NAMES.get(channel, channel)}" + (" (not found in Applications)" if ok is False else "")}
    have = downloaded() if mac_app() else None
    return {"channel": "", "name": "Chromium", "ready": have, "offer": bool(mac_app() and not have), "job": job,
            "detail": "Headstart's own Chromium" + ("" if have or not mac_app() else ": not downloaded yet")}


def start_install(run=subprocess.run) -> bool:
    """Start the Chromium download on a background thread. False if one is already running or this is not
    the Mac app (source installs use `playwright install chromium` themselves)."""
    if not mac_app() or browsers_dir() is None:
        return False
    with _lock:
        if _job["state"] == "running":
            return False
        _job.update(state="running", error="", started=time.time())
    threading.Thread(target=_install, args=(run,), name="browser-download", daemon=True).start()
    return True


def _install(run) -> None:
    try:
        from playwright._impl._driver import compute_driver_executable, get_driver_env
        node, cli = compute_driver_executable()
        env = get_driver_env()
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_dir())
        log.info("downloading Playwright's Chromium into %s", browsers_dir())
        r = run([node, cli, "install", "chromium"], env=env, capture_output=True, text=True,
                timeout=INSTALL_TIMEOUT, stdin=subprocess.DEVNULL)
        if r.returncode != 0 or not downloaded():
            tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
            raise RuntimeError(f"the download did not finish ({tail[0][:200]})")
        log.info("Chromium download finished")
        with _lock:
            _job.update(state="done", error="")
    except Exception as e:
        log.warning("Chromium download failed: %s", e)
        with _lock:
            _job.update(state="failed", error=str(e)[:300])
