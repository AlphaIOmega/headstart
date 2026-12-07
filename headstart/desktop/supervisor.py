"""Starts the engine process, checks it is the one we started, restarts it after a crash (with backoff), and
stops it on request. Runs on its own thread inside the tray app."""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from . import paths
from .engine import STOP_EVENT, read_runtime

log = logging.getLogger("headstart.desktop.supervisor")

READY_TIMEOUT = 120          # seconds: first start on a slow laptop, with antivirus scanning every file
STOP_TIMEOUT = 15


class Backoff:
    """Delays between restarts: base, 2x base, 4x base ... up to `cap`. More than `max_crashes` crashes
    inside `window` seconds means give up (None) until reset()."""

    def __init__(self, base: float = 2, cap: float = 300, window: float = 600, max_crashes: int = 5,
                 clock: Callable[[], float] = time.monotonic):
        self.base, self.cap, self.window, self.max_crashes, self.clock = base, cap, window, max_crashes, clock
        self.crashes: deque[float] = deque()

    def record_crash(self) -> float | None:
        now = self.clock()
        self.crashes.append(now)
        while self.crashes and now - self.crashes[0] > self.window:
            self.crashes.popleft()
        if len(self.crashes) >= self.max_crashes:
            return None
        return min(self.cap, self.base * 2 ** (len(self.crashes) - 1))

    def reset(self) -> None:
        self.crashes.clear()


def check_health(port: int, instance: str, timeout: float = 3) -> bool:
    """The dashboard on `port` answers and reports `instance`: it is our engine, not another program."""
    import httpx
    try:
        # trust_env=False: a proxy configured for the person's browsing must never see localhost traffic.
        r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=timeout, trust_env=False)
        return r.status_code == 200 and r.json().get("instance") == instance
    except Exception:
        return False


class Supervisor:
    STATES = ("starting", "running", "restarting", "stopped", "failed")

    def __init__(self, home: Path, on_state: Callable[[str, str], None] = lambda s, d: None,
                 popen=subprocess.Popen, backoff: Backoff | None = None, health=check_health):
        self.home = home
        self.on_state = on_state
        self.popen = popen
        self.backoff = backoff or Backoff()
        self.health = health
        self.state = "stopped"
        self.detail = ""
        self.port: int | None = None
        self.instance: str | None = None
        self.proc = None
        self._job = None
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- public ---------------------------------------------------------------------------------

    @property
    def url(self) -> str | None:
        return f"http://127.0.0.1:{self.port}" if self.state == "running" and self.port else None

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stopping.clear()
            self._thread = threading.Thread(target=self._loop, name="supervisor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Stop the engine and the restart loop. Blocks until the engine has exited (at most ~STOP_TIMEOUT s)."""
        self._stopping.set()
        self._wake.set()
        self._end_child()
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(STOP_TIMEOUT + 5)
        self._set("stopped", "")

    def restart(self) -> None:
        """Stop, forget earlier crashes, start again (the tray's "Restart engine")."""
        self.stop()
        self.backoff.reset()
        self.start()

    # ---- the loop ---------------------------------------------------------------------------------

    def _set(self, state: str, detail: str) -> None:
        if (state, detail) == (self.state, self.detail):
            return
        self.state, self.detail = state, detail
        log.info("engine %s %s", state, detail)
        try:
            self.on_state(state, detail)
        except Exception:
            log.exception("state callback failed")

    def _loop(self) -> None:
        while not self._stopping.is_set():
            self._set("starting", "")
            try:
                self._spawn()
            except Exception as e:
                log.exception("could not start the engine")
                self._crashed(f"could not start: {e}")
                continue
            if self._wait_ready():
                self._set("running", "")
                code = self.proc.wait()
                if self._stopping.is_set():
                    break
                self._crashed(f"stopped unexpectedly (exit code {code})")
            elif not self._stopping.is_set():
                self._end_child()
                self._crashed("did not start in time" if self.proc and self.proc.poll() is None
                              else f"exited while starting (exit code {self.proc.poll() if self.proc else '?'})")
        self._end_child()            # a stop that landed while the engine was being started
        self.port = self.instance = None

    def _crashed(self, why: str) -> None:
        self.port = self.instance = None
        delay = self.backoff.record_crash()
        if delay is None:
            self._set("failed", f"{why}; stopped retrying after repeated failures")
            self._stopping.set()
            return
        self._set("restarting", f"{why}; trying again in {int(delay)} s")
        self._wake.clear()
        self._wake.wait(delay)

    def _spawn(self) -> None:
        from ..util import no_window
        cmd = paths.self_command("--engine", "--parent", str(os.getpid()))
        self.proc = self.popen(cmd, cwd=str(self.home), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, close_fds=True, **no_window())
        if os.name == "nt":
            try:
                from . import winapi
                if self._job is None:
                    self._job = winapi.KillOnCloseJob()
                self._job.assign(int(self.proc._handle))
            except Exception:
                # The engine also watches for this process to exit, so it still cannot outlive us.
                log.exception("could not put the engine in a job object")

    def _wait_ready(self) -> bool:
        deadline = time.monotonic() + READY_TIMEOUT
        while time.monotonic() < deadline and not self._stopping.is_set():
            if self.proc.poll() is not None:
                return False
            info = read_runtime(self.home)
            if info and info.get("pid") == self.proc.pid and self.health(info["port"], info["instance"]):
                self.port, self.instance = info["port"], info["instance"]
                return True
            time.sleep(0.25)
        return False

    def _end_child(self) -> None:
        p = self.proc
        if not p or p.poll() is not None:
            return
        asked = False
        if os.name == "nt":
            from . import winapi
            asked = winapi.signal_event(STOP_EVENT.format(pid=p.pid))
        else:
            p.terminate()                      # SIGTERM: the daemon's own handler shuts down cleanly
            asked = True
        try:
            p.wait(STOP_TIMEOUT if asked else 1)
        except subprocess.TimeoutExpired:
            log.warning("engine did not stop in %s s; ending it", STOP_TIMEOUT)
            p.kill()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                log.error("engine pid %s would not end", p.pid)
