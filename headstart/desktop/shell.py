"""The tray app (`Headstart.exe`): one per Windows user. Owns the tray icon, the window, the engine
supervisor, and the owner's switches (phone access, keep awake, start at sign-in, update check)."""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import paths

log = logging.getLogger("headstart.desktop.shell")

MUTEX = "Local\\Headstart.Shell.v1"
SHOW_EVENT = "Local\\Headstart.Show.v1"
QUIT_EVENT = "Local\\Headstart.Quit.v1"
APP_ID = "Headstart.App"           # also set on the installer's shortcuts, so the taskbar groups them

STATUS_TEXT = {
    "starting": "Starting…",
    "running": "Running: watching job boards",
    "restarting": "Restarting",
    "stopped": "Stopped",
    "failed": "Stopped: it keeps failing (see the log)",
}


def request_quit(timeout: float = 30) -> int:
    """`Headstart.exe --quit` (used by the installer): ask a running copy to quit and wait for it."""
    from . import winapi
    if not winapi.signal_event(QUIT_EVENT):
        return 0                                   # nothing running
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        m = winapi.Mutex(MUTEX)
        gone = not m.existed
        m.close()
        if gone:
            return 0
        time.sleep(0.5)
    return 1


class Shell:
    def __init__(self, home: Path, background: bool):
        from .prefs import Prefs
        from .supervisor import Supervisor
        from .window import AppWindow
        self.home = home
        self.background = background
        self.prefs = Prefs(home / "data" / "desktop.json")
        self.window = AppWindow(home)
        self.browser_mode = False                  # no WebView2: "Open" uses the default browser
        self.icon = None
        self.loaded_port: int | None = None        # the engine port the window was signed in to
        self.reload_when_running = False           # the window showed "Restarting…": sign in again after
        self.want_window = not background
        self.quitting = False
        self.update = None
        self.sup = Supervisor(home, on_state=self._on_engine_state)
        self._lock = threading.Lock()
        self._awake_wake = threading.Event()

    # ---- start-up ------------------------------------------------------------------------------

    def run(self) -> None:
        from . import winapi
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass
        self._first_run()
        self._refresh_sign_in_entry()
        self._listen(SHOW_EVENT, self.open)
        self._listen(QUIT_EVENT, self.quit)
        self.icon = self._make_icon()
        self.browser_mode = winapi.webview2_version() is None
        threading.Thread(target=self._keep_awake_loop, name="keep-awake", daemon=True).start()
        threading.Thread(target=self._update_loop, name="updates", daemon=True).start()
        if self.browser_mode:
            log.warning("WebView2 runtime not found; using the default browser")
            self.sup.start()
            self.icon.run(setup=self._icon_ready)             # tray loop on this thread
        else:
            self.icon.run_detached(setup=self._icon_ready)
            self.window.on_first_hide = self._told_about_tray
            self.window.create(hidden=self.background, message="This takes a few seconds.")
            # The engine starts once the window loop runs, so the window exists when the engine is ready.
            self.window.start(self.sup.start)                  # window loop on this thread, until Quit
        log.info("Headstart app closed")

    def _first_run(self) -> None:
        if self.prefs["first_run_done"]:
            return
        from .. import db
        from ..config import load_config
        from .prefs import apply_first_run_defaults
        cfg = load_config(fresh=True)
        db.init(cfg.db_path)
        made = apply_first_run_defaults(cfg, self.prefs)
        log.info("first run: set %s", ", ".join(made) or "nothing")

    def _listen(self, name: str, action) -> None:
        from . import winapi
        ev = winapi.Event(name)

        def loop():
            while True:
                ev.wait()
                try:
                    action()
                except Exception:
                    log.exception("handling %s failed", name)
        threading.Thread(target=loop, name=name.split("\\")[-1], daemon=True).start()

    def _icon_ready(self, icon) -> None:
        icon.visible = True

    # ---- engine state ------------------------------------------------------------------------------

    def _on_engine_state(self, state: str, detail: str) -> None:
        self._awake_wake.set()
        if self.icon:
            from .icons import tray_image
            self.icon.icon = tray_image({"running": "ok", "failed": "bad"}.get(state, "busy"))
            self.icon.title = f"Headstart: {STATUS_TEXT.get(state, state)}"[:120]
            self.icon.update_menu()
        if state == "running":
            if (self.want_window or self.reload_when_running
                    or (self.loaded_port and self.loaded_port != self.sup.port)):
                self.reload_when_running = False
                self._load_dashboard()
        elif state == "failed":
            self._notify("Headstart has stopped", "It failed to start several times. Use the tray menu: "
                                                  "Open log, or Restart engine.")
            if not self.browser_mode:
                self.window.message("Headstart could not start. Use the tray icon's menu: Open log, or Restart engine.")
        elif state == "restarting" and not self.browser_mode and self.loaded_port:
            self.loaded_port = None
            self.reload_when_running = True
            self.window.message("Restarting the engine…")

    def _entry_url(self) -> str | None:
        """A one-time sign-in link for this computer (2 minutes, single use, loopback only)."""
        base = self.sup.url
        if not base:
            return None
        from .. import db, onboarding
        from ..config import load_config
        cfg = load_config(fresh=True)
        db.init(cfg.db_path)
        return f"{base}/setup/enter?key={onboarding.new_entry_key(minutes=2)}&next=/"

    def _load_dashboard(self) -> None:
        with self._lock:
            url = self._entry_url()
            if not url:
                return
            self.loaded_port = self.sup.port
            if self.browser_mode:
                if self.want_window:
                    webbrowser.open(url)
            else:
                self.window.open(url, self.sup.url)
                if self.want_window:
                    self.window.show()
            self.want_window = False

    # ---- menu actions (they run on the tray thread; slow ones move to a worker) ------------------

    def open(self, *_):
        self.want_window = True
        if self.sup.state != "running":
            if not self.browser_mode:
                self.window.show()
            return
        if self.browser_mode or self.loaded_port != self.sup.port:
            self._load_dashboard()
        else:
            self.window.show()
            self.want_window = False

    def quit(self, *_):
        if self.quitting:
            return
        self.quitting = True

        def work():
            log.info("quitting")
            self.sup.stop()
            self._awake_wake.set()                         # the keep-awake thread sees quitting and lets go
            if self.icon:
                self.icon.stop()
            if not self.browser_mode:
                self.window.destroy()
        threading.Thread(target=work, name="quit", daemon=True).start()

    def restart_engine(self, *_):
        threading.Thread(target=self.sup.restart, name="restart", daemon=True).start()

    def open_data_folder(self, *_):
        os.startfile(str(self.home))                       # noqa: S606 - our own folder

    def open_log(self, *_):
        f = paths.log_file(self.home)
        os.startfile(str(f if f.exists() else f.parent))   # noqa: S606

    def about(self, *_):
        from .. import __version__
        from . import build_info, winapi
        repo = f"\nhttps://github.com/{build_info.REPO}" if build_info.REPO else ""
        threading.Thread(target=winapi.message_box, daemon=True, args=(
            f"Headstart {__version__}\n\nYour data: {self.home}\nLog: {paths.log_file(self.home)}{repo}\n\n"
            "Headstart never submits an application, never signs in anywhere for you, and sends your "
            "documents only to the AI you connected.", "About Headstart")).start()

    # ---- switches ------------------------------------------------------------------------------

    def _cfg(self):
        from ..config import load_config
        return load_config(fresh=True)

    def phone_on(self, *_) -> bool:
        from .prefs import phone_access_on
        try:
            return phone_access_on(self._cfg())
        except Exception:
            return False

    def toggle_phone(self, *_):
        threading.Thread(target=self._toggle_phone, name="phone-access", daemon=True).start()

    def _toggle_phone(self):
        from .. import onboarding
        from ..cli import _lan_ip
        from . import firewall, winapi
        cfg = self._cfg()
        port = int(cfg["dashboard"].get("port") or 8765)
        program = sys.executable
        if not self.phone_on():
            if not winapi.ask_yes_no(
                    "Phone access lets your phone open Headstart's dashboard over your home Wi-Fi.\n\n"
                    "• Windows will ask for administrator approval once, to allow Headstart on private "
                    "networks (home, work) and block it on public ones (cafés, airports).\n"
                    "• Your phone signs in with the dashboard password.\n"
                    "• Traffic on your home network is not encrypted. For use away from home, Tailscale "
                    "is the safer choice (see the guide).\n\nTurn phone access on?", "Phone access"):
                return
            try:
                firewall.apply(True, program)
            except winapi.ElevationCancelled:
                winapi.message_box("Phone access stays off: the administrator step was cancelled.", "Phone access")
                return
            except Exception as e:
                log.exception("firewall change failed")
                winapi.message_box(f"Phone access stays off: {e}", "Phone access", winapi.MB_ICONWARNING)
                return
            ip = _lan_ip()
            onboarding.save_settings(cfg, {"dashboard": {"host": "0.0.0.0", "public_url": f"http://{ip}:{port}"}})
            self.sup.restart()
            winapi.message_box(f"Phone access is on.\n\nOn your phone (same Wi-Fi) open:\nhttp://{ip}:{self.sup.port or port}\n\n"
                               f"Dashboard password: {cfg['dashboard'].get('password') or '(see Settings)'}",
                               "Phone access")
        else:
            onboarding.save_settings(cfg, {"dashboard": {"host": "127.0.0.1", "public_url": f"http://127.0.0.1:{port}"}})
            self.sup.restart()                    # listening on this PC only, before touching the firewall
            try:
                firewall.apply(False, program)
            except winapi.ElevationCancelled:
                winapi.message_box("Phone access is off: Headstart now listens on this PC only. The firewall "
                                   "rules were left in place because the administrator step was cancelled; "
                                   "they do nothing while phone access is off.", "Phone access")
            except Exception as e:
                log.exception("firewall change failed")
                winapi.message_box(f"Phone access is off. Removing the firewall rules failed: {e}", "Phone access")
        if self.icon:
            self.icon.update_menu()

    def awake_on(self, *_) -> bool:
        return bool(self.prefs["keep_awake"])

    def toggle_awake(self, *_):
        self.prefs.set(keep_awake=not self.prefs["keep_awake"])
        self._awake_wake.set()
        self._refresh_menu()

    def _sign_in_command(self) -> str:
        return paths.sign_in_command()

    def sign_in_on(self, *_) -> bool:
        from . import winapi
        return winapi.run_at_sign_in() is not None and not winapi.startup_disabled_in_windows()

    def toggle_sign_in(self, *_):
        from . import winapi
        winapi.set_run_at_sign_in(None if self.sign_in_on() else self._sign_in_command())
        if self.icon:
            self.icon.update_menu()

    def _refresh_sign_in_entry(self) -> None:
        """After an update or a move, point an existing sign-in entry at this copy (never add one)."""
        from . import winapi
        try:
            cur = winapi.run_at_sign_in()
            if cur is not None and cur != self._sign_in_command():
                winapi.set_run_at_sign_in(self._sign_in_command())
        except OSError:
            log.exception("could not update the sign-in entry")

    def updates_on(self, *_) -> bool:
        return bool(self.prefs["update_check"])

    def toggle_updates(self, *_):
        self.prefs.set(update_check=not self.prefs["update_check"])
        self._refresh_menu()

    def _refresh_menu(self) -> None:
        if self.icon:
            self.icon.update_menu()

    def open_update(self, *_):
        from . import build_info
        from .updates import release_page_ok
        url = self.prefs["latest_url"]
        if release_page_ok(url, build_info.REPO):
            webbrowser.open(url)

    def update_label(self, *_) -> str:
        return f"Update available: {self.prefs['latest_seen']} (open download page)"

    def update_visible(self, *_) -> bool:
        from .. import __version__
        from .updates import newer
        return bool(self.prefs["latest_seen"]) and newer(self.prefs["latest_seen"], __version__)

    # ---- background loops -----------------------------------------------------------------------

    def _keep_awake_loop(self) -> None:
        # SetThreadExecutionState belongs to the calling thread, so only this thread ever calls it.
        from . import winapi
        held = None
        while not self.quitting:
            want = bool(self.prefs["keep_awake"]) and self.sup.state in ("running", "starting", "restarting") \
                and winapi.on_mains_power()
            if want != held:
                winapi.hold_awake(want)
                held = want
                log.info("keep awake: %s", "on (plugged in)" if want else "off")
            self._awake_wake.wait(60)                      # also woken by the switch and engine changes
            self._awake_wake.clear()
        winapi.hold_awake(False)

    def _update_loop(self) -> None:
        from .. import __version__
        from . import build_info
        from .updates import check
        time.sleep(90)                                     # not during start-up
        while not self.quitting:
            if self.prefs["update_check"] and build_info.REPO:
                found = check(build_info.REPO, __version__)
                self.prefs.set(last_update_check=time.strftime("%Y-%m-%dT%H:%M:%S"))
                if found and found["version"] != self.prefs["latest_seen"]:
                    self.prefs.set(latest_seen=found["version"], latest_url=found["url"])
                    self._notify("Headstart update available",
                                 f"Version {found['version']} is out. Open it from the tray menu.")
                if self.icon:
                    self.icon.update_menu()
            for _ in range(24 * 60):
                if self.quitting:
                    return
                time.sleep(60)

    # ---- tray ------------------------------------------------------------------------------------

    def _notify(self, title: str, message: str) -> None:
        try:
            if self.icon:
                self.icon.notify(message, title)
        except Exception:
            log.exception("notification failed")

    def _told_about_tray(self) -> None:
        if not self.prefs["told_about_tray"]:
            self.prefs.set(told_about_tray=True)
            self._notify("Headstart is still running", "It keeps watching job boards from the tray. "
                                                      "Right-click the icon for options, or Quit.")

    def _make_icon(self):
        import pystray
        from pystray import Menu, MenuItem as Item

        from .icons import tray_image
        menu = Menu(
            Item("Open Headstart", self.open, default=True),
            Item(lambda _: STATUS_TEXT.get(self.sup.state, self.sup.state)
                 + (f": {self.sup.detail[:60]}" if self.sup.state in ("restarting", "failed") and self.sup.detail else ""),
                 None, enabled=False),
            Menu.SEPARATOR,
            Item("Phone access", self.toggle_phone, checked=self.phone_on),
            Item("Keep awake while plugged in", self.toggle_awake, checked=self.awake_on),
            Item("Start when I sign in", self.toggle_sign_in, checked=self.sign_in_on),
            Item("Check for updates automatically", self.toggle_updates, checked=self.updates_on),
            Item(self.update_label, self.open_update, visible=self.update_visible),
            Menu.SEPARATOR,
            Item("Restart engine", self.restart_engine),
            Item("Open data folder", self.open_data_folder),
            Item("Open log", self.open_log),
            Item("About Headstart", self.about),
            Menu.SEPARATOR,
            Item("Quit Headstart", self.quit),
        )
        return pystray.Icon("Headstart", tray_image("busy"), "Headstart: starting", menu)


def main(background: bool = False) -> int:
    from . import winapi
    home = paths.prepare()
    from .engine import setup_logging
    setup_logging(home, "app.log")
    mutex = winapi.Mutex(MUTEX)
    if mutex.existed:
        # Already running for this Windows user: bring its window forward instead.
        mutex.close()
        winapi.signal_event(SHOW_EVENT)
        return 0
    try:
        Shell(home, background).run()
    except Exception:
        log.exception("the Headstart app failed")
        winapi.message_box("Headstart hit a problem and has to close. Details are in the log:\n"
                           f"{paths.shell_log_file(home)}", "Headstart", winapi.MB_ICONWARNING)
        return 1
    finally:
        mutex.close()
    return 0
