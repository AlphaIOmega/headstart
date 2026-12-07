"""Checks for the path launchd -> `headstart run` -> worker AI lane -> `claude -p`.

`headstart doctor` used to test the AI engine in the Terminal's environment, which proves nothing about
the LaunchAgent: launchd gives the daemon its own PATH, and every failure on this path is quiet (the
scanner keeps its heartbeat while scoring and drafting stand still). Each function returns doctor rows
(ok, name, detail): ok True = fine, False = fix, None = note. Nothing here writes anything.
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import ROOT, Config
from .util import age_minutes, iso_in, now_iso

AGENT, WATCHDOG = "com.headstart", "com.headstart.watchdog"
REQUIRED_FLAGS = ("--json-schema", "--tools", "--system-prompt")
Row = tuple


def agent_plist(label: str = AGENT, home: Path | None = None) -> Path:
    return (home or Path.home()) / "Library/LaunchAgents" / f"{label}.plist"


def read_plist(path: Path) -> dict | None:
    try:
        return plistlib.loads(path.read_bytes())
    except Exception:
        return None


def launchd_env(plist: dict | None, home: Path | None = None) -> dict:
    """The environment the daemon really gets: launchd's bare default plus the plist's variables."""
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home or Path.home())}
    for k in ("USER", "LOGNAME", "TMPDIR", "SHELL"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    env.update({k: str(v) for k, v in ((plist or {}).get("EnvironmentVariables") or {}).items()})
    return env


def agent_state(label: str, run=subprocess.run) -> dict | None:
    """{"pid": int|None, "exit": int|None} from `launchctl list <label>`, or None when not loaded."""
    try:
        p = run(["launchctl", "list", label], capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    if p.returncode != 0:
        return None
    pid = re.search(r'"PID" = (\d+);', p.stdout)
    code = re.search(r'"LastExitStatus" = (-?\d+);', p.stdout)
    return {"pid": int(pid.group(1)) if pid else None, "exit": int(code.group(1)) if code else None}


def _started(pid: int, run=subprocess.run) -> float | None:
    try:
        out = run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=10).stdout.strip()
        return datetime.strptime(out, "%a %b %d %H:%M:%S %Y").timestamp() if out else None
    except Exception:
        return None


def _newest_source() -> float:
    return max((p.stat().st_mtime for p in (ROOT / "headstart").rglob("*.py")), default=0.0)


def _app_rows(cfg: Config) -> list[Row]:
    """Inside a desktop app: is the engine the app started answering, and is the scanner alive?"""
    from . import ops, service
    st = service.status(root=cfg.root)
    rows: list[Row] = [(st["running"], "Headstart app", st["detail"] + (f" (pid {st['pid']})" if st.get("pid") else ""))]
    if st["running"]:
        age = ops.heartbeat_age_minutes(cfg)
        limit = float(cfg["ops"].get("heartbeat_stale_minutes", 20))
        rows.append((age is not None and age <= limit, "Scanner heartbeat",
                     "no heartbeat file yet" if age is None else f"{age:.0f} min ago"))
    return rows


def _other_system_rows(cfg: Config) -> list[Row]:
    """Linux and Windows: what the service manager says, plus the heartbeat."""
    from . import ops, service
    if service.desktop_app():
        return _app_rows(cfg)
    st = service.status(root=cfg.root)
    if not st["installed"]:
        return [(None, "Start at login", "not installed: run  headstart service install")]
    rows: list[Row] = [(True, "Start at login", "installed for this folder"),
                       (st["running"], "Daemon", f"running (pid {st['pid']})" if st["running"] and st.get("pid")
                        else ("running" if st["running"] else "installed but not running: headstart service start"))]
    age = ops.heartbeat_age_minutes(cfg)
    limit = float(cfg["ops"].get("heartbeat_stale_minutes", 20))
    if st["running"]:
        rows.append((age is not None and age <= limit, "Scanner heartbeat",
                     "no heartbeat file yet" if age is None else f"{age:.0f} min ago"))
    return rows


def agent_rows(cfg: Config, home: Path | None = None, run=subprocess.run) -> list[Row]:
    """Is the LaunchAgent installed, pointing at this folder, loaded, alive, and running today's code?"""
    from . import service
    if home is None and service.desktop_app():
        return _app_rows(cfg)                         # the app runs the engine; LaunchAgents are not ours
    if home is None and service.system() != "mac":
        return _other_system_rows(cfg)
    path = agent_plist(AGENT, home)
    if not path.exists():
        return [(None, "Start at login", "not installed: run  headstart service install")]
    plist = read_plist(path)
    if plist is None:
        return [(False, "Start at login", f"{path} cannot be read as a plist; run  headstart service install")]
    rows: list[Row] = []
    theirs = (plist.get("EnvironmentVariables") or {}).get("HEADSTART_HOME") or ""
    if theirs and Path(theirs).exists() and Path(theirs).resolve() != ROOT.resolve():
        return [(None, "Start at login", f"another copy of Headstart ({theirs}) starts at login on this computer; "
                                         "this copy does not. To switch:  headstart service install --replace")]
    args = [str(a) for a in plist.get("ProgramArguments") or []]
    missing = [a for a in args if a.startswith("/") and not Path(a).exists()]
    wd = plist.get("WorkingDirectory") or ""
    if missing:
        rows.append((False, "Start at login", "the LaunchAgent points at a missing file: " + ", ".join(missing)
                     + " (launchd retries every 30 s without telling you; run  headstart service install)"))
    elif wd and Path(wd).resolve() != ROOT.resolve():
        rows.append((False, "Start at login", f"the LaunchAgent runs {wd}, not this folder ({ROOT}); run  headstart service install"))
    else:
        rows.append((True, "Start at login", "LaunchAgent installed and pointing here"))
    st = agent_state(AGENT, run)
    if st is None:
        rows.append((False, "Daemon", f"installed but not loaded: launchctl load \"{path}\""))
    elif not st["pid"]:
        rows.append((False, "Daemon", f"loaded but not running (last exit status {st['exit']}); "
                                      "read the end of data/headstart.log"))
    else:
        started = _started(st["pid"], run)
        if started and _newest_source() > started + 2:
            rows.append((False, "Daemon", f"running (pid {st['pid']}) but on code older than the files on disk; "
                                          "restart:  headstart service restart"))
        else:
            rows.append((True, "Daemon", f"running (pid {st['pid']})"))
    from . import ops
    age = ops.heartbeat_age_minutes(cfg)
    limit = float(cfg["ops"].get("heartbeat_stale_minutes", 20))
    if st and st["pid"]:
        rows.append((age is not None and age <= limit, "Scanner heartbeat",
                     "no heartbeat file yet" if age is None else f"{age:.0f} min ago"
                     + ("" if age <= limit else f" (stale: over {limit:.0f} min, so no boards are being scanned)")))
    return rows


def watchdog_rows(cfg: Config, home: Path | None = None, run=subprocess.run) -> list[Row]:
    from . import service
    if service.desktop_app():
        return [(True, "Watchdog", "the Headstart app restarts the engine if it stops")]
    if home is None and service.system() != "mac":
        return _watchdog_file_rows(cfg, "Watchdog")
    path = agent_plist(WATCHDOG, home)
    if not path.exists():
        return [(None, "Watchdog", "not installed: run  headstart service install")]
    if agent_state(WATCHDOG, run) is None:
        return [(False, "Watchdog", f"installed but not loaded, so nothing will tell you if Headstart stops: "
                                    f"launchctl load \"{path}\"")]
    state_f = cfg.data_dir / "watchdog.json"
    try:
        import json
        mins = (time.time() - float(json.loads(state_f.read_text()).get("checked", 0))) / 60
    except Exception:
        mins = None
    if mins is None or mins > 15:
        return [(False, "Watchdog", "loaded, but it has not completed a check in the last 15 minutes "
                                    "(see data/watchdog.log)")]
    return [(True, "Watchdog", f"loaded; last check {mins:.0f} min ago")]


def other_engine_rows(cfg: Config, live: bool = True) -> list[Row]:
    """Any connection other than the Claude plan login: is it configured, and does one small call work?"""
    from .llm import PROVIDERS, engine_label, make_engine, provider
    name = provider(cfg)
    if name == "none":
        return [(False, "AI connection", "none yet: run  headstart setup  and connect one")]
    info = PROVIDERS.get(name) or {}
    engine = make_engine(cfg)
    rows: list[Row] = []
    what = f"{info.get('name', name)} (shown as {engine_label(cfg)})"
    if info.get("kind") == "plan" and not engine.binary:
        return [(False, "AI connection", f"{what}: no `{info.get('cli')}` command found. {getattr(engine, 'login_hint', '')}")]
    if info.get("kind") == "api" and not cfg["ai"].get("api_key"):
        return [(False, "AI connection", f"{what}: no key saved. Setup → AI connection")]
    if info.get("experimental"):
        rows.append((None, "AI connection", f"{what} was built from documentation and not tested by Headstart's authors"))
    missing = [t for t in ("fast", "balanced", "strong") if not engine.model_for(t)]
    if missing and info.get("kind") != "plan":
        rows.append((False, "AI models", f"no model chosen for: {', '.join(missing)}. Setup → AI connection"))
    if not live:
        rows.append((None, "AI connection", f"{what}; live check skipped"))
        return rows
    ok, detail = engine.health()
    rows.append((ok, "AI connection", f"{what}: working" if ok else f"{what}: {detail}"))
    return rows


def engine_rows(cfg: Config, live: bool = True, home: Path | None = None, engine_factory=None) -> list[Row]:
    """Find and (optionally) call the CLI the way the LaunchAgent will: with launchd's PATH, not the Terminal's."""
    from .llm import ClaudeCodeEngine, _flags, find_claude, provider
    if cfg["ai"].get("engine") == "mock":
        return [(None, "AI engine", "mock engine (ai.engine: mock)")]
    if provider(cfg) != "claude_code":
        return other_engine_rows(cfg, live=live)
    from . import service
    # LaunchAgents exist only on macOS, and the Mac app does not use one (its engine has the app's PATH).
    mac = home is not None or (service.system() == "mac" and not service.desktop_app())
    path = agent_plist(AGENT, home)
    plist = read_plist(path) if mac and path.exists() else None
    env = launchd_env(plist, home) if plist else None
    where = ("as launchd runs it" if plist else "from this Terminal; no LaunchAgent installed yet") if mac \
        else "as Headstart runs it"
    binary = find_claude(cfg, path=env["PATH"] if env else None, fallbacks=True)
    terminal = find_claude(cfg)
    rows: list[Row] = []
    if not binary:
        return [(False, "AI engine", f"Claude Code CLI not found {where}"
                 + (f"; this Terminal finds {terminal}, so add its folder to PATH in {path} (`headstart service install` run from this Terminal does this)"
                    if terminal and plist else ". Install it: https://claude.com/claude-code"))]
    if "Application Support/Claude/claude-code" in binary:
        rows.append((False, "AI engine binary", f"{where}, only the desktop app's bundled CLI is found ({binary}); "
                     "it is not logged in outside the app. Install the standalone CLI or set ai.claude_bin"))
    elif terminal and Path(terminal).resolve() != Path(binary).resolve():
        rows.append((None, "AI engine binary", f"launchd uses {binary}; this Terminal uses {terminal}. "
                                               "Each has its own login"))
    flags = _flags(binary)
    lost = [f for f in REQUIRED_FLAGS if f not in flags]
    if lost:
        rows.append((False, "AI engine flags", f"{binary} does not offer {', '.join(lost)}; calls would run without "
                     "the schema, with tools on, or without the system prompt. Update Claude Code"))
    if not live:
        rows.append((None, "AI engine", f"found at {binary} ({where}); live check skipped"))
        return rows
    engine = (engine_factory or ClaudeCodeEngine)(cfg)
    engine.base_env, engine.binary_override = env, binary
    ok, detail = engine.health()
    rows.append((ok, "AI engine", f"working {where} ({binary})" if ok else
                 f"{detail} ({where})\n{' ' * 27}Fix: run  \"{binary}\"  in Terminal, type /login, then re-run doctor."))
    return rows


def _watchdog_file_rows(cfg: Config, name: str) -> list[Row]:
    """Linux and Windows: the watchdog's own state file says whether it has been running."""
    import json
    try:
        mins = (time.time() - float(json.loads((cfg.data_dir / "watchdog.json").read_text()).get("checked", 0))) / 60
    except Exception:
        return [(None, name, "has not run yet (it is installed by  headstart service install)")]
    return [(mins <= 15, name, f"last check {mins:.0f} min ago" + ("" if mins <= 15 else " (it should run every 5)"))]


def lane_rows(cfg: Config) -> list[Row]:
    """Are the AI lanes doing work? All from the database, so it describes the running daemon."""
    from . import pipeline
    rows: list[Row] = []
    down = pipeline.engine_down()
    if down:
        rows.append((False, "AI paused", f"{down.get('reason', '')} Retrying after {down.get('until', '')[11:16]} UTC; "
                                         "new roles are pushed unscored meanwhile"))
    marks = ",".join("?" * len(db.LLM_KINDS))
    waiting = db.q1(f"SELECT COUNT(*) n, MIN(COALESCE(not_before, created_at)) oldest FROM tasks WHERE status='queued' "
                    f"AND kind IN ({marks}) AND (not_before IS NULL OR not_before<=?)", [*db.LLM_KINDS, now_iso()])
    last_ok = db.scalar("SELECT MAX(ts) FROM llm_calls WHERE ok=1 AND model<>'mock' AND purpose<>'health'")
    n, oldest = waiting["n"] or 0, age_minutes(waiting["oldest"]) if waiting["oldest"] else None
    since = "never" if not last_ok else f"{age_minutes(last_ok) or 0:.0f} min ago"
    if n and oldest is not None and oldest > 20 and not down:
        rows.append((False, "AI queue", f"{n} AI task(s) ready, the oldest for {oldest:.0f} min; last successful call "
                                        f"{since}. The AI lanes are stuck or the daemon is not running"))
    else:
        rows.append((True if last_ok else None, "AI queue",
                     f"{n} ready to run; last successful call {since}" if last_ok else
                     "no real AI call has succeeded yet from this database"))
    day = iso_in(days=-1)
    bad = db.q1("SELECT COUNT(*) n, MAX(ts) ts FROM llm_calls WHERE ok=0 AND ts>=?", (day,))
    good = db.scalar("SELECT COUNT(*) FROM llm_calls WHERE ok=1 AND ts>=?", (day,)) or 0
    if bad["n"]:
        err = db.scalar("SELECT error FROM llm_calls WHERE ok=0 ORDER BY id DESC LIMIT 1") or ""
        rows.append((False if bad["n"] > good else None, "AI errors (24 h)",
                     f"{bad['n']} failed, {good} worked; latest: {err[:110]}"))
    failed = db.q("SELECT kind, COUNT(*) n, MAX(error) e FROM tasks WHERE status='failed' AND finished_at>=? "
                  "GROUP BY kind", (day,))
    if failed:
        rows.append((False, "Tasks given up (24 h)", "; ".join(f"{r['n']} {r['kind']} ({(r['e'] or '')[:60]})"
                                                               for r in failed)))
    cap = int(cfg["ai"].get("daily_call_limit", 250))
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    used = db.scalar("SELECT COUNT(*) FROM llm_calls WHERE ts>=?",
                     (midnight.astimezone(timezone.utc).isoformat(timespec="seconds"),)) or 0
    if used >= cap * 0.8:
        rows.append((used < cap, "AI daily cap", f"{used} of {cap} calls used today"
                     + ("" if used < cap else "; AI work is paused until midnight (ai.daily_call_limit)")))
    return rows


def blind_spot_rows(cfg: Config) -> list[Row]:
    rows: list[Row] = []
    if not cfg["ops"].get("healthcheck_url"):
        rows.append((None, "Outside check", "ops.healthcheck_url is blank: if this computer restarts and nobody logs in, "
                                            "Headstart and its watchdog both stay off and nothing can tell you"))
    return rows


def all_rows(cfg: Config, live_ai: bool = True) -> list[Row]:
    return (engine_rows(cfg, live=live_ai) + agent_rows(cfg) + lane_rows(cfg) + watchdog_rows(cfg)
            + blind_spot_rows(cfg))
