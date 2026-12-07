"""The engine process: scanner, AI workers and the dashboard.

Windows: `Headstart.exe --engine`, started and supervised by the tray app (shell.py). It stops when the tray
sets the event `Local\\Headstart.EngineStop.<engine pid>`, or when the tray process goes away.

Mac: `headstart-engine --engine --control`, started and supervised by the Swift menu-bar app. It talks to
the app over two inherited pipes (control.py): the first line it reads is the Keychain settings key, and it
stops on a "stop" command, on SIGTERM, or when the pipe closes because the app has gone.

Either way it binds the dashboard socket itself, then writes data/runtime.json (port, pid, a random
instance id) once the dashboard accepts connections.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

from . import paths

log = logging.getLogger("headstart.desktop.engine")

PORT_RANGE = range(8766, 8785)
STOP_EVENT = "Local\\Headstart.EngineStop.{pid}"


def bind_dashboard(host: str, preferred: int) -> socket.socket:
    """A listening socket on `preferred`, or the first free port in PORT_RANGE. On Windows the socket is
    exclusive (SO_EXCLUSIVEADDRUSE): no other program can bind the same port and take its connections."""
    last: OSError | None = None
    for port in [preferred, *[p for p in PORT_RANGE if p != preferred]]:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        s = socket.socket(family, socket.SOCK_STREAM)
        try:
            if os.name == "nt":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            # Never SO_REUSEADDR: on macOS/BSD it lets this socket bind 127.0.0.1:<port> beside another
            # program's wildcard listener on the same port and take its local connections.
            s.bind((host, port))
            s.listen(128)
            s.set_inheritable(False)
            return s
        except OSError as e:
            last = e
            s.close()
    raise OSError(f"no free port for the dashboard ({preferred}, {PORT_RANGE.start}-{PORT_RANGE.stop - 1}): {last}")


def write_runtime(home: Path, info: dict) -> None:
    from ..config import replace_file
    f = paths.runtime_file(home)
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(info), encoding="utf-8")
    replace_file(tmp, f)


def read_runtime(home: Path) -> dict | None:
    try:
        data = json.loads(paths.runtime_file(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("port"), int) or not isinstance(data.get("instance"), str):
        return None
    return data


def clear_runtime(home: Path, pid: int) -> None:
    info = read_runtime(home)
    if info and info.get("pid") == pid:
        try:
            paths.runtime_file(home).unlink()
        except OSError:
            pass


def _watch_for_stop(shutdown, parent_pid: int | None) -> None:
    """Windows: wake on the tray's stop event, or when the tray process exits (belt and braces: the job
    object the tray put us in ends us anyway if it dies)."""
    if os.name != "nt":
        return
    from . import winapi
    ev = winapi.Event(STOP_EVENT.format(pid=os.getpid()))

    def on_event():
        ev.wait()
        log.info("stop requested by the Headstart app")
        shutdown()

    threading.Thread(target=on_event, name="stop-event", daemon=True).start()
    if parent_pid:
        def on_parent():
            winapi.wait_for_process_exit(parent_pid)
            log.warning("the Headstart app (pid %s) has gone; stopping", parent_pid)
            shutdown()
        threading.Thread(target=on_parent, name="parent-watch", daemon=True).start()


def setup_logging(home: Path, name: str = "headstart.log") -> None:
    root = logging.getLogger()
    if any(getattr(h, "_headstart", False) for h in root.handlers):
        return
    h = logging.FileHandler(home / "data" / name, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s  %(message)s", datefmt="%m-%d %H:%M:%S"))
    h._headstart = True
    root.addHandler(h)
    root.setLevel(logging.INFO)


def run(parent_pid: int | None = None, smoke: bool = False, control: bool = False) -> int:
    home = paths.prepare()
    setup_logging(home)
    import asyncio

    # A stop can arrive before the dashboard is up (the person quits during start-up): remember it and act
    # as soon as the shutdown function exists.
    state = {"shutdown": None, "stop": False}
    lock = threading.Lock()

    def request_stop():
        with lock:
            state["stop"] = True
            fn = state["shutdown"]
        if fn:
            fn()

    chan = None
    if paths.is_mac() and not control:
        # The Mac engine's secrets need the key only the app holds, so it runs only under the app. The build
        # machine's smoke test is the exception: it runs in a scratch folder with a throwaway key.
        if not (smoke and os.environ.get("HEADSTART_HOME")):
            log.error("the Mac engine runs only under the Headstart app (or as --smoke in a scratch folder)")
            print("The Headstart engine is started by the Headstart app. Open Headstart instead.", file=sys.stderr)
            return 2
        from . import macsecrets
        macsecrets.set_key(os.urandom(macsecrets.KEY_BYTES))
    if control:
        # Mac app: the settings key comes first, before anything reads config.yaml (its secrets need it).
        from . import macsecrets
        from .control import Channel, open_pipes
        inp, out = open_pipes()
        chan = Channel(inp, out, handlers={}, on_eof=request_stop)
        key, connected = chan.read_key()
        if not connected:
            log.info("the Headstart app went away before the engine started")
            return 0
        if key:
            macsecrets.set_key(key)

    from .. import __version__, daemon, db
    from ..config import load_config
    from .prefs import Prefs, apply_first_run_defaults

    cfg = load_config()
    db.init(cfg.db_path)
    made = apply_first_run_defaults(cfg, Prefs(home / "data" / "desktop.json"))
    if made:
        log.info("first run: set %s", ", ".join(made))
    if not cfg["dashboard"].get("password"):            # never run the app's dashboard without one
        from .. import onboarding
        onboarding.ensure_basics(cfg)

    dash = cfg["dashboard"]
    host = str(dash.get("host") or "127.0.0.1")
    sock = bind_dashboard(host, int(dash.get("port") or 8765))
    port = sock.getsockname()[1]
    if port != int(dash.get("port") or 8765):
        log.warning("port %s was busy; the dashboard uses %s this time", dash.get("port"), port)
    dash["port"] = port                                  # in memory only: config.yaml is not rewritten
    if host in ("127.0.0.1", "localhost", "::1"):
        dash["public_url"] = f"http://127.0.0.1:{port}"
    else:
        dash["public_url"] = phone_url(str(dash.get("public_url") or ""), port)
    instance = secrets.token_hex(16)
    cfg["_instance"] = instance
    pid = os.getpid()
    result = {"code": 0}

    def on_listening(shutdown):
        write_runtime(home, {"port": port, "pid": pid, "instance": instance, "version": __version__,
                             "started": time.time()})
        log.info("Headstart %s engine listening on %s:%s", __version__, host, port)
        if chan:
            from .prefs import phone_access_on
            chan.send("listening", port=port, instance=instance, version=__version__,
                      phone=phone_access_on(cfg), public_url=str(dash.get("public_url") or ""))
        if smoke:
            ok = _smoke_check(port, instance)
            result["code"] = 0 if ok else 3
            shutdown()

    def remember(shutdown):
        with lock:
            state["shutdown"] = shutdown
            early = state["stop"]
        if early:
            shutdown()
            return
        on_listening(shutdown)

    if chan:
        chan.handlers.update(control_handlers(cfg, port, request_stop))
        chan.start()
    _watch_for_stop(request_stop, parent_pid)

    try:
        asyncio.run(daemon.run(cfg, on_listening=remember, sockets=[sock]))
    finally:
        clear_runtime(home, pid)
        try:
            sock.close()
        except OSError:
            pass
        if chan:
            chan.send("stopping")
            end_children()
    log.info("engine stopped (code %s)", result["code"])
    return result["code"]


def phone_url(current: str, port: int) -> str:
    """public_url while phone access is on. A URL the person set to a name (a Tailscale address, say) is kept
    as is. One pointing at an IP address, or none, is rebuilt from this computer's LAN address and the port
    actually in use: the configured port may have been busy, and the LAN address may have changed."""
    from urllib.parse import urlsplit
    import ipaddress
    try:
        hostname = urlsplit(current).hostname or ""
    except ValueError:
        hostname = ""
    if hostname and hostname != "localhost":
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            return current                           # a name the person chose: keep it
    from ..cli import _lan_ip
    return f"http://{_lan_ip()}:{port}"


def control_handlers(cfg, port: int, request_stop) -> dict:
    """The Mac app's commands (control.py). Each returns the fields of its reply."""
    from .. import __version__, onboarding

    def entry_key(_msg):
        return {"key": onboarding.new_entry_key(minutes=2)}

    def set_phone(msg):
        on = msg.get("on") is True
        from ..config import load_config
        fresh = load_config(fresh=True)
        configured = int(fresh["dashboard"].get("port") or 8765)
        if on:
            url = phone_url("", port)
            onboarding.save_settings(fresh, {"dashboard": {"host": "0.0.0.0", "public_url": url}})
            return {"on": True, "url": url, "password": str(fresh["dashboard"].get("password") or "")}
        onboarding.save_settings(fresh, {"dashboard": {"host": "127.0.0.1",
                                                      "public_url": f"http://127.0.0.1:{configured}"}})
        return {"on": False}

    def check_updates(_msg):
        from . import build_info
        from .updates import check
        return {"found": check(build_info.REPO, __version__) if build_info.REPO else None}

    def stop(_msg):
        log.info("stop requested by the Headstart app")
        request_stop()
        return {}

    return {"entry_key": entry_key, "set_phone": set_phone, "check_updates": check_updates, "stop": stop}


def end_children() -> None:
    """Mac: the app starts the engine as the leader of its own process group, so browsers and AI command
    tools the engine started are in that group. Ask them all to stop. Does nothing unless this process
    really leads its group, so it can never signal the app or anything else."""
    if os.name == "nt" or os.getpgrp() != os.getpid():
        return
    import signal
    old = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        os.killpg(os.getpgrp(), signal.SIGTERM)
    except OSError:
        pass
    finally:
        signal.signal(signal.SIGTERM, old)


def _smoke_check(port: int, instance: str) -> bool:
    """Used by the build machine after installing: the dashboard answers and is this engine, the bundled
    templates and static files are there, the packaged program runs in UTF-8 mode, and time zones load
    (Windows has no system time-zone database; the bundled tzdata package is the only source)."""
    import httpx
    from zoneinfo import ZoneInfo
    problems = []
    if paths.frozen() and not sys.flags.utf8_mode:
        problems.append("not in UTF-8 mode (the spec's 'X utf8' option is missing)")
    try:
        ZoneInfo("America/New_York"), ZoneInfo("UTC")
    except Exception as e:
        problems.append(f"time zones do not load ({e}); is tzdata bundled?")
    base = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(timeout=10, trust_env=False) as c:
            r = c.get(f"{base}/health")
            if r.status_code != 200 or r.json().get("instance") != instance:
                problems.append(f"/health: {r.status_code} {r.text[:200]}")
            r = c.get(f"{base}/login")
            if r.status_code != 200 or "<form" not in r.text:
                problems.append(f"/login (templates): {r.status_code}")
            r = c.get(f"{base}/static/app.css")
            if r.status_code != 200 or not r.text.strip():
                problems.append(f"/static/app.css: {r.status_code}")
    except Exception as e:
        problems.append(f"request failed: {e}")
    for p in problems:
        log.error("smoke check: %s", p)
    if not problems:
        log.info("smoke check passed")
    return not problems
