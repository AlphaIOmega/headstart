"""Keeping Headstart running in the background: start at login, restart if it stops, and a watchdog.

  macOS    two LaunchAgents in ~/Library/LaunchAgents (the login session: the AI command-line tools
           need the keychain, and the prefill browser needs the screen)
  Linux    systemd user units in ~/.config/systemd/user (service, watchdog service + timer)
  Windows  two Task Scheduler tasks for the signed-in user (at log on; every 5 minutes)

Only the macOS path has been run for real. The Linux and Windows paths are written from each
system's documentation and are covered by tests that check the files and commands produced, not by
a run on those systems; `headstart doctor` reports what it finds either way.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .config import ROOT, Config
from .util import no_window

LABEL, WATCHDOG = "com.headstart", "com.headstart.watchdog"
UNIT, WATCHDOG_UNIT = "headstart", "headstart-watchdog"
TASK, WATCHDOG_TASK = "Headstart", "Headstart Watchdog"


APP_MANAGED = ("The Headstart app runs and restarts Headstart itself. Use its tray icon (Restart engine, "
               "Start when I sign in) instead of the service commands.")


def desktop_app() -> bool:
    """Running inside the Windows app (Headstart.exe / headstart-cli.exe), where the tray supervises the
    engine and starts at sign-in; the Task Scheduler service below is for source installs only."""
    return os.environ.get("HEADSTART_APP") == "windows"


def _desktop_status(root: Path) -> dict:
    from .desktop.engine import read_runtime
    from .desktop.supervisor import check_health
    info = read_runtime(root)
    running = bool(info) and check_health(info["port"], info["instance"])
    return {"system": "windows", "installed": True, "running": running, "pid": info.get("pid") if running else None,
            "app": True, "detail": "running in the Headstart app" if running else "the Headstart app is not running"}


def system() -> str:
    if sys.platform == "darwin":
        return "mac"
    if os.name == "nt":
        return "windows"
    return "linux"


def python() -> str:
    """The interpreter to run the service with: this environment's own."""
    return sys.executable


def _run(cmd: list[str], run=subprocess.run, timeout: int = 30) -> subprocess.CompletedProcess | None:
    try:
        return run(cmd, capture_output=True, text=True, timeout=timeout, **no_window())
    except Exception:
        return None


def cli_dirs(cfg: Config | None = None) -> list[str]:
    """Folders the AI command-line tools live in, so the background service can find them: a service
    does not get the PATH a terminal has."""
    found = []
    for name in ("claude", "codex", "gemini", "ollama"):
        p = shutil.which(name)
        if p:
            found.append(str(Path(p).parent))
    home = Path.home()
    usual = [home / ".local/bin", home / ".claude/local", Path("/opt/homebrew/bin"), Path("/usr/local/bin"),
             home / ".npm-global/bin", home / ".bun/bin"]
    out: list[str] = []
    for d in [*found, *(str(u) for u in usual)]:
        if d not in out:
            out.append(d)
    return out


# ---- macOS ---------------------------------------------------------------------------------

def agent_path(label: str = LABEL, home: Path | None = None) -> Path:
    return (home or Path.home()) / "Library/LaunchAgents" / f"{label}.plist"


def mac_plists(root: Path = ROOT, py: str | None = None) -> dict[str, dict]:
    py = py or python()
    path = ":".join([*cli_dirs(), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    main = {
        "Label": LABEL,
        # caffeinate keeps the computer awake while Headstart runs.
        "ProgramArguments": ["/usr/bin/caffeinate", "-is", py, "-m", "headstart", "run"],
        "WorkingDirectory": str(root),
        "EnvironmentVariables": {"HEADSTART_HOME": str(root), "PATH": path},
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30, "ProcessType": "Interactive",
        "StandardOutPath": str(root / "data/headstart.log"), "StandardErrorPath": str(root / "data/headstart.log"),
    }
    dog = {
        "Label": WATCHDOG,
        "ProgramArguments": [py, "-m", "headstart", "watchdog"],
        "WorkingDirectory": str(root),
        "EnvironmentVariables": {"HEADSTART_HOME": str(root)},
        "StartInterval": 300, "RunAtLoad": False,
        "StandardOutPath": str(root / "data/watchdog.log"), "StandardErrorPath": str(root / "data/watchdog.log"),
    }
    return {LABEL: main, WATCHDOG: dog}


# ---- Linux ---------------------------------------------------------------------------------

def unit_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".config/systemd/user"


def linux_units(root: Path = ROOT, py: str | None = None) -> dict[str, str]:
    py = py or python()
    path = ":".join([*cli_dirs(), "/usr/local/bin", "/usr/bin", "/bin"])
    q = lambda p: str(p).replace("%", "%%")      # noqa: E731  (systemd reads % as a specifier)
    main = f"""[Unit]
Description=Headstart job-search agent
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory={q(root)}
Environment="HEADSTART_HOME={q(root)}"
Environment="PATH={q(path)}"
ExecStart="{q(py)}" -m headstart run
Restart=always
RestartSec=30
StandardOutput=append:{q(root / 'data/headstart.log')}
StandardError=append:{q(root / 'data/headstart.log')}

[Install]
WantedBy=default.target
"""
    dog = f"""[Unit]
Description=Headstart watchdog (pushes to your phone if Headstart has stopped)

[Service]
Type=oneshot
WorkingDirectory={q(root)}
Environment="HEADSTART_HOME={q(root)}"
ExecStart="{q(py)}" -m headstart watchdog
"""
    timer = """[Unit]
Description=Run the Headstart watchdog every 5 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
"""
    return {f"{UNIT}.service": main, f"{WATCHDOG_UNIT}.service": dog, f"{WATCHDOG_UNIT}.timer": timer}


# ---- Windows -------------------------------------------------------------------------------

def windows_commands(root: Path = ROOT, py: str | None = None) -> dict[str, list[str]]:
    """schtasks commands that create the two tasks. pythonw.exe runs without a console window."""
    py = py or python()
    pyw = str(Path(py).with_name("pythonw.exe"))
    if os.name == "nt" and not Path(pyw).exists():
        pyw = py
    log = root / "data" / "headstart.log"
    main = f'"{pyw}" -m headstart run --log "{log}"'
    dog = f'"{pyw}" -m headstart watchdog'
    return {
        TASK: ["schtasks", "/Create", "/F", "/TN", TASK, "/SC", "ONLOGON", "/RL", "LIMITED", "/TR", main],
        WATCHDOG_TASK: ["schtasks", "/Create", "/F", "/TN", WATCHDOG_TASK, "/SC", "MINUTE", "/MO", "5",
                        "/RL", "LIMITED", "/TR", dog],
    }


# ---- install / control -------------------------------------------------------------------------

class OtherCopy(Exception):
    """Another copy of Headstart on this computer already starts at login."""


def other_copy(root: Path, home: Path | None = None) -> str:
    """The folder of a different Headstart that is already set up to start at login, or ""."""
    kind = system()
    if kind == "mac":
        path = agent_path(LABEL, home)
        try:
            plist = plistlib.loads(path.read_bytes()) if path.exists() else {}
        except Exception:
            return ""
        there = (plist.get("EnvironmentVariables") or {}).get("HEADSTART_HOME") or ""
    elif kind == "linux":
        unit = unit_dir(home) / f"{UNIT}.service"
        m = re.search(r'HEADSTART_HOME=([^"\n]+)', unit.read_text(encoding="utf-8", errors="replace")) if unit.exists() else None
        there = m.group(1).replace("%%", "%") if m else ""
    else:
        return ""
    return there if there and Path(there).exists() and not _same_folder(there, root) else ""


def install(cfg: Config, start: bool = True, home: Path | None = None, run=subprocess.run,
            replace: bool = False) -> list[str]:
    """Set Headstart up to start at login, with its watchdog. Safe to repeat. Returns what was done.
    Raises OtherCopy when a different copy already holds the login slot, unless replace=True."""
    if desktop_app():
        return [APP_MANAGED]
    root, out = cfg.root, []
    there = other_copy(root, home)
    if there and not replace:
        raise OtherCopy(there)
    (root / "data").mkdir(exist_ok=True)
    kind = system()
    if kind == "mac":
        d = agent_path(LABEL, home).parent
        d.mkdir(parents=True, exist_ok=True)
        for label, body in mac_plists(root).items():
            path = agent_path(label, home)
            if start:
                _run(["launchctl", "unload", str(path)], run)
            path.write_bytes(plistlib.dumps(body))
            out.append(f"wrote {path}")
            if start:
                r = _run(["launchctl", "load", str(path)], run)
                out.append(f"started {label}" if r and r.returncode == 0 else f"could not start {label}: "
                           f"{(r.stderr if r else 'launchctl not found').strip()[:120]}")
    elif kind == "linux":
        d = unit_dir(home)
        d.mkdir(parents=True, exist_ok=True)
        for name, body in linux_units(root).items():
            (d / name).write_text(body, encoding="utf-8")
            out.append(f"wrote {d / name}")
        if start:
            _run(["systemctl", "--user", "daemon-reload"], run)
            for unit in (f"{UNIT}.service", f"{WATCHDOG_UNIT}.timer"):
                r = _run(["systemctl", "--user", "enable", "--now", unit], run)
                out.append(f"started {unit}" if r and r.returncode == 0 else
                           f"could not start {unit}: {(r.stderr if r else 'systemctl not found').strip()[:120]}")
            out.append("to keep it running while you are logged out:  loginctl enable-linger $USER")
    else:
        for name, cmd in windows_commands(root).items():
            r = _run(cmd, run)
            out.append(f"created the scheduled task \"{name}\"" if r and r.returncode == 0 else
                       f"could not create the task \"{name}\": {(r.stderr or r.stdout if r else 'schtasks not found').strip()[:120]}")
        if start:
            r = _run(["schtasks", "/Run", "/TN", TASK], run)
            out.append("started Headstart" if r and r.returncode == 0 else "could not start it: run  headstart service start")
    return out


def uninstall(home: Path | None = None, run=subprocess.run) -> list[str]:
    if desktop_app():
        return [APP_MANAGED]
    kind, out = system(), []
    if kind == "mac":
        for label in (LABEL, WATCHDOG):
            path = agent_path(label, home)
            if path.exists():
                _run(["launchctl", "unload", str(path)], run)
                path.unlink()
                out.append(f"removed {path}")
    elif kind == "linux":
        for unit in (f"{UNIT}.service", f"{WATCHDOG_UNIT}.timer"):
            _run(["systemctl", "--user", "disable", "--now", unit], run)
        for name in linux_units():
            p = unit_dir(home) / name
            if p.exists():
                p.unlink()
                out.append(f"removed {p}")
        _run(["systemctl", "--user", "daemon-reload"], run)
    else:
        for name in (TASK, WATCHDOG_TASK):
            _run(["schtasks", "/End", "/TN", name], run)
            r = _run(["schtasks", "/Delete", "/F", "/TN", name], run)
            if r and r.returncode == 0:
                out.append(f"removed the scheduled task \"{name}\"")
    return out or ["nothing was installed"]


def control(action: str, home: Path | None = None, run=subprocess.run) -> tuple[bool, str]:
    """start | stop | restart the background service. → (worked, what happened)."""
    if desktop_app():
        return False, APP_MANAGED
    kind = system()
    if kind == "mac":
        path = agent_path(LABEL, home)
        if not path.exists():
            return False, "not installed: run  headstart service install"
        if action == "restart" and status(home, run)["running"]:
            r = _run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"], run)
        elif action == "stop":
            r = _run(["launchctl", "unload", str(path)], run)
        else:
            _run(["launchctl", "unload", str(path)], run)
            r = _run(["launchctl", "load", str(path)], run)
    elif kind == "linux":
        r = _run(["systemctl", "--user", action, f"{UNIT}.service"], run)
    else:
        if action in ("stop", "restart"):
            r = _run(["schtasks", "/End", "/TN", TASK], run)
        if action in ("start", "restart"):
            r = _run(["schtasks", "/Run", "/TN", TASK], run)
    ok = bool(r and r.returncode == 0)
    return ok, {"start": "started", "stop": "stopped", "restart": "restarted"}[action] if ok else \
        f"could not {action}: {((r.stderr or r.stdout) if r else 'the system tool was not found').strip()[:160]}"


def status(home: Path | None = None, run=subprocess.run, root: Path | None = None) -> dict:
    """{"system", "installed", "running", "pid", "detail"} for the service that runs THIS copy of
    Headstart (`root`, default the folder this code is in). A service set up for another copy on the
    same computer counts as not installed here."""
    kind = system()
    root = Path(root or ROOT)
    if desktop_app():
        return _desktop_status(root)
    out = {"system": kind, "installed": False, "running": False, "pid": None, "detail": ""}
    if kind == "mac":
        path = agent_path(LABEL, home)
        try:
            plist = plistlib.loads(path.read_bytes()) if path.exists() else None
        except Exception:
            plist = None
        if plist is not None:
            env_home = (plist.get("EnvironmentVariables") or {}).get("HEADSTART_HOME") or plist.get("WorkingDirectory") or ""
            out["installed"] = _same_folder(env_home, root)
            out["elsewhere"] = env_home if not out["installed"] else ""
        r = _run(["launchctl", "list", LABEL], run, timeout=10) if out["installed"] else None
        if r and r.returncode == 0:
            m = re.search(r'"PID" = (\d+);', r.stdout)
            out.update(running=bool(m), pid=int(m.group(1)) if m else None)
    elif kind == "linux":
        unit = unit_dir(home) / f"{UNIT}.service"
        out["installed"] = unit.exists() and str(root) in unit.read_text(encoding="utf-8", errors="replace")
        r = _run(["systemctl", "--user", "show", f"{UNIT}.service", "-p", "ActiveState,MainPID"], run, timeout=10) \
            if out["installed"] else None
        if r and r.returncode == 0:
            pid = re.search(r"MainPID=(\d+)", r.stdout)
            out.update(running="ActiveState=active" in r.stdout,
                       pid=int(pid.group(1)) if pid and pid.group(1) != "0" else None)
    else:
        r = _run(["schtasks", "/Query", "/TN", TASK, "/V", "/FO", "LIST"], run, timeout=15)
        if r and r.returncode == 0 and str(root).lower() in r.stdout.lower():
            out.update(installed=True, running=bool(re.search(r"Status:\s+Running", r.stdout)))
    out["detail"] = ("running" if out["running"] else "installed, not running") if out["installed"] else "not installed"
    return out


def _same_folder(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, ValueError):
        return False


def restart_hint() -> str:
    """The command a person types to restart Headstart, for alerts and messages."""
    if desktop_app():
        return "right-click the Headstart icon in the taskbar tray, then Restart engine"
    return "headstart service restart"


def machine() -> str:
    """How pages and alerts refer to the computer Headstart runs on."""
    return "the computer that runs Headstart"
