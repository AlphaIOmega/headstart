"""The Windows app's logic that runs on any system: restart backoff, the update check, the window's link
bridge, the firewall script, first-run settings, the engine's port and runtime file, and a real
supervisor run. The Windows-only parts (tray, window, job object, registry) are covered by the build
machine's install test and docs/windows-test-checklist.md."""
import base64
import json
import os
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

from headstart.desktop import engine, firewall, prefs, supervisor, updates, window


# ---- restart backoff -------------------------------------------------------------------------------

def test_backoff_doubles_then_gives_up_and_forgets_old_crashes():
    now = [0.0]
    b = supervisor.Backoff(base=2, cap=300, window=600, max_crashes=5, clock=lambda: now[0])
    assert [b.record_crash() for _ in range(4)] == [2, 4, 8, 16]
    assert b.record_crash() is None, "five crashes inside ten minutes: stop retrying"
    b.reset()
    assert b.record_crash() == 2
    now[0] = 1000                                   # the earlier crash is outside the window now
    assert b.record_crash() == 2


def test_backoff_is_capped():
    b = supervisor.Backoff(base=100, cap=300, window=10_000, max_crashes=99, clock=lambda: 0)
    assert [b.record_crash() for _ in range(4)] == [100, 200, 300, 300]


# ---- update check ------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,parsed", [("0.3.1", (0, 3, 1)), ("v1.10.0", (1, 10, 0)), ("0.4.0-rc1", None),
                                         ("latest", None), ("", None), ("1.2", None), (" v0.3.2 ", (0, 3, 2))])
def test_parse_version(text, parsed):
    assert updates.parse_version(text) == parsed


def test_newer():
    assert updates.newer("0.3.1", "0.3.0") and updates.newer("v1.0.0", "0.9.9") and updates.newer("0.10.0", "0.9.0")
    assert not updates.newer("0.3.0", "0.3.0") and not updates.newer("0.2.9", "0.3.0") and not updates.newer("x", "0.3.0")


def _answer(status=200, **data):
    return lambda url: types.SimpleNamespace(status_code=status, json=lambda: data)


REPO = "pat-example/headstart"


def test_update_check_offers_only_a_newer_full_release_on_the_repos_own_page():
    page = f"https://github.com/{REPO}/releases/tag/v0.3.1"
    assert updates.check(REPO, "0.3.0", _answer(tag_name="v0.3.1", html_url=page)) == {"version": "0.3.1", "url": page}
    assert updates.check(REPO, "0.3.1", _answer(tag_name="v0.3.1", html_url=page)) is None
    assert updates.check(REPO, "0.3.0", _answer(tag_name="v0.4.0", html_url=page, prerelease=True)) is None
    assert updates.check(REPO, "0.3.0", _answer(tag_name="v0.4.0", html_url=page, draft=True)) is None
    assert updates.check(REPO, "0.3.0", _answer(404)) is None
    for bad in ("https://evil.example/releases/v9", "https://github.com/other/repo/releases/tag/v9",
                f"https://github.com/{REPO}/releases/tag/v9\r\nX: y", f"http://github.com/{REPO}/releases/tag/v9",
                "file:///C:/Windows/System32/calc.exe"):
        assert updates.check(REPO, "0.3.0", _answer(tag_name="v9.0.0", html_url=bad)) is None, bad


def test_update_check_survives_errors_and_refuses_odd_repo_names():
    def boom(url):
        raise OSError("offline")
    assert updates.check(REPO, "0.3.0", boom) is None
    assert updates.check(REPO, "0.3.0", lambda url: types.SimpleNamespace(status_code=200, json=lambda: ["list"])) is None
    called = []
    for bad in ("", "no-slash", "a/b/c", "../../x/y", "own er/repo"):
        assert updates.check(bad, "0.3.0", lambda url: called.append(url)) is None
    assert called == [], "no request for a malformed repository name"


# ---- window bridge -----------------------------------------------------------------------------------

@pytest.mark.parametrize("url,ok", [
    ("https://boards.greenhouse.io/acme/jobs/1", True), ("http://example.com", True),
    ("javascript:alert(1)", False), ("file:///C:/Windows/System32/calc.exe", False), ("ms-settings:privacy", False),
    ("search-ms:query=x", False), ("https://", False), ("https://x.example/\r\nevil", False), ("", False),
    ("https://x.example/" + "a" * 5000, False),
])
def test_window_opens_only_web_links_externally(url, ok, monkeypatch):
    opened = []
    monkeypatch.setattr(window.webbrowser, "open", lambda u: opened.append(u))
    assert window.Bridge().open_external(url) is ok
    assert opened == ([url] if ok else [])


def test_bridge_exposes_one_method():
    public = [n for n in dir(window.Bridge()) if not n.startswith("_")]
    assert public == ["open_external"]


def test_status_page_escapes_its_message():
    assert "<b>" not in window.status_page("<b>x</b>") and "&lt;b&gt;" in window.status_page("<b>x</b>")


# ---- firewall script ---------------------------------------------------------------------------------

def test_firewall_script_quotes_the_program_and_scopes_the_rules():
    prog = r"C:\Users\O'Brien & Co\AppData\Local\Programs\Headstart\Headstart.exe"
    on = firewall.script(True, prog)
    assert "'C:\\Users\\O''Brien & Co\\AppData\\Local\\Programs\\Headstart\\Headstart.exe'" in on
    assert "-Profile Private" in on and "-Action Allow" in on and "-LocalPort 8765-8784" in on
    assert "-Action Block" in on and "-Profile Public" in on
    assert on.count("New-NetFirewallRule") == 2 and "Remove-NetFirewallRule -Group 'Headstart'" in on
    off = firewall.script(False, prog)
    assert "New-NetFirewallRule" not in off and "Remove-NetFirewallRule" in off
    assert base64.b64decode(firewall.encoded(on)).decode("utf-16-le") == on


def test_firewall_ports_match_the_engine_range():
    lo, hi = (int(x) for x in firewall.PORTS.split("-"))
    assert lo == 8765 and hi == engine.PORT_RANGE.stop - 1 and engine.PORT_RANGE.start == 8766


# ---- first-run settings and the app's own preferences --------------------------------------------------

def test_first_run_makes_the_dashboard_local_only_with_a_password(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(prefs, "default_browser_channel", lambda: "msedge")
    p = prefs.Prefs(tmp_path / "desktop.json")
    cfg["dashboard"]["password"] = ""
    made = prefs.apply_first_run_defaults(cfg, p)
    assert made and p["first_run_done"]
    assert cfg["dashboard"]["host"] == "127.0.0.1" and cfg["dashboard"]["public_url"].startswith("http://127.0.0.1:")
    assert cfg["dashboard"]["password"] and cfg["apply"]["browser_channel"] == "msedge"
    assert not prefs.phone_access_on(cfg)
    # Later runs leave the person's choices alone.
    cfg["dashboard"]["host"] = "0.0.0.0"
    assert prefs.apply_first_run_defaults(cfg, p) == [] and prefs.phone_access_on(cfg)


def test_prefs_ignore_unknown_and_wrongly_typed_values(tmp_path):
    f = tmp_path / "desktop.json"
    f.write_text(json.dumps({"keep_awake": "yes", "update_check": False, "evil": 1}))
    p = prefs.Prefs(f)
    assert p["keep_awake"] is True and p["update_check"] is False
    with pytest.raises(KeyError):
        p.set(evil=2)
    p.set(keep_awake=False)
    assert prefs.Prefs(f)["keep_awake"] is False
    f.write_text("{not json")
    assert prefs.Prefs(f)["keep_awake"] is True


# ---- engine: port and runtime file ---------------------------------------------------------------------

def test_dashboard_socket_steps_aside_when_its_port_is_taken():
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]
    try:
        s = engine.bind_dashboard("127.0.0.1", port)
        try:
            assert s.getsockname()[1] != port and s.getsockname()[1] in engine.PORT_RANGE
            assert not s.get_inheritable()
        finally:
            s.close()
    finally:
        taken.close()


def test_runtime_file_round_trip_and_only_its_owner_clears_it(tmp_path):
    (tmp_path / "data").mkdir()
    engine.write_runtime(tmp_path, {"port": 8766, "pid": 42, "instance": "abc"})
    assert engine.read_runtime(tmp_path)["port"] == 8766
    engine.clear_runtime(tmp_path, pid=7)
    assert engine.read_runtime(tmp_path) is not None
    engine.clear_runtime(tmp_path, pid=42)
    assert engine.read_runtime(tmp_path) is None
    (tmp_path / "data" / "runtime.json").write_text('{"port": "8766", "instance": 1}')
    assert engine.read_runtime(tmp_path) is None, "a malformed file is ignored"


# ---- supervisor -------------------------------------------------------------------------------------

class _Dead:
    """A process that exits at once."""
    pid = 999_999

    def __init__(self, *a, **k):
        pass

    def poll(self):
        return 1

    def wait(self, timeout=None):
        return 1


def test_supervisor_retries_with_backoff_then_reports_failure(tmp_path):
    (tmp_path / "data").mkdir()
    states = []
    sup = supervisor.Supervisor(tmp_path, on_state=lambda s, d: states.append((s, d)), popen=_Dead,
                                backoff=supervisor.Backoff(base=0.01, cap=0.02, max_crashes=3))
    sup.start()
    sup._thread.join(10)
    names = [s for s, _ in states]
    assert names.count("starting") == 3 and names.count("restarting") == 2 and names[-1] == "failed"
    assert "exited while starting" in states[-1][1] and sup.url is None


def test_supervisor_never_trusts_a_runtime_file_from_another_process(tmp_path):
    (tmp_path / "data").mkdir()

    class Alive(_Dead):
        pid = 4242

        def poll(self):
            return None

        def kill(self):
            pass

        def terminate(self):
            pass

    engine.write_runtime(tmp_path, {"port": 8766, "pid": 1, "instance": "someone-else"})
    sup = supervisor.Supervisor(tmp_path, popen=Alive, health=lambda port, inst: True)
    sup.proc = Alive()
    supervisor.READY_TIMEOUT, old = 0.6, supervisor.READY_TIMEOUT
    try:
        assert sup._wait_ready() is False, "the file names another pid"
        engine.write_runtime(tmp_path, {"port": 8766, "pid": 4242, "instance": "mine"})
        sup.health = lambda port, inst: False
        assert sup._wait_ready() is False, "right pid, but the port does not answer as that instance"
        sup.health = lambda port, inst: (port, inst) == (8766, "mine")
        assert sup._wait_ready() is True and sup.port == 8766
    finally:
        supervisor.READY_TIMEOUT = old


@pytest.mark.skipif(os.name == "nt", reason="on Windows the build machine's install test runs the real app")
@pytest.mark.skipif(sys.platform == "darwin", reason="the Mac engine runs only under the Mac app's control "
                                                    "pipes (test_mac_engine_runs_under_control_pipes)")
def test_supervisor_runs_a_real_engine_and_stops_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HEADSTART_HOME", str(tmp_path))
    # The engine is a child process started in the data folder: it finds this checkout through PYTHONPATH,
    # as it would not on a machine where the package is not installed (CI installs only the locked deps).
    src = str(Path(__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")])))
    (tmp_path / "data").mkdir()
    states = []
    sup = supervisor.Supervisor(tmp_path, on_state=lambda s, d: states.append(s))
    sup.start()
    import time
    deadline = time.monotonic() + 90
    while sup.state != "running" and time.monotonic() < deadline and sup.state != "failed":
        time.sleep(0.2)
    try:
        assert sup.state == "running", states
        assert supervisor.check_health(sup.port, sup.instance)
        assert not supervisor.check_health(sup.port, "not-the-instance")
        proc = sup.proc
    finally:
        sup.stop()
    assert proc.poll() is not None and sup.state == "stopped"
    assert engine.read_runtime(tmp_path) is None, "the engine removed its runtime file"


# ---- entry point and import order ------------------------------------------------------------------

def test_app_explains_itself_off_windows():
    if sys.platform == "win32":
        pytest.skip("Windows runs the app")
    from headstart.desktop.main import main
    assert main([]) == 2


def test_desktop_modules_do_not_import_settings_before_the_data_folder_is_chosen():
    code = ("import sys; import headstart.desktop.main, headstart.desktop.paths, headstart.desktop.supervisor, "
            "headstart.desktop.updates, headstart.desktop.window, headstart.desktop.firewall, headstart.desktop.icons, "
            "headstart.desktop.prefs, headstart.desktop.cli_entry; print('headstart.config' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


def test_inside_the_app_the_service_commands_defer_to_the_tray(cfg, monkeypatch, tmp_path):
    from headstart import selfcheck, service
    monkeypatch.setenv("HEADSTART_APP", "windows")
    st = service.status(root=tmp_path)
    assert st["app"] and st["installed"] and not st["running"] and "not running" in st["detail"]
    assert service.install(cfg) == [service.APP_MANAGED] and service.uninstall() == [service.APP_MANAGED]
    assert service.control("restart") == (False, service.APP_MANAGED)
    assert "tray" in service.restart_hint()
    assert selfcheck.watchdog_rows(cfg)[0][0] is True
    (tmp_path / "data").mkdir(exist_ok=True)          # the cfg fixture already made it
    engine.write_runtime(tmp_path, {"port": 8766, "pid": 1, "instance": "x"})
    monkeypatch.setattr(supervisor, "check_health", lambda port, inst: (port, inst) == (8766, "x"))
    st = service.status(root=tmp_path)
    assert st["running"] and st["pid"] == 1 and st["detail"] == "running in the Headstart app"


def _bare_shell(port=8765):
    """A Shell with fakes in place of the window, tray icon and supervisor (the real ones need Windows)."""
    import threading

    from headstart.desktop import shell as shell_mod
    s = object.__new__(shell_mod.Shell)
    s.icon = None
    s.browser_mode = False
    s.want_window = False
    s.loaded_port = None
    s.reload_when_running = False
    s._awake_wake = threading.Event()
    s.sup = types.SimpleNamespace(port=port)
    s.messages, s.loads = [], []
    s.window = types.SimpleNamespace(message=s.messages.append)
    s._load_dashboard = lambda: (s.loads.append(s.sup.port), setattr(s, "loaded_port", s.sup.port))
    s._notify = lambda *a: None
    return s


def test_window_signs_in_again_after_an_engine_restart_on_the_same_port():
    s = _bare_shell()
    s.loaded_port = 8765                       # the window shows the dashboard
    s._on_engine_state("restarting", "")
    assert s.messages == ["Restarting the engine…"] and s.loaded_port is None
    s._on_engine_state("starting", "")
    s._on_engine_state("running", "")
    assert s.loads == [8765]                   # not left on the "Restarting" page
    s._on_engine_state("running", "")
    assert s.loads == [8765]                   # and only once


def test_a_hidden_window_that_never_loaded_is_not_loaded_by_a_restart():
    s = _bare_shell()
    s._on_engine_state("restarting", "")
    s._on_engine_state("running", "")
    assert s.loads == [] and s.messages == []


def test_sign_in_command_matches_the_installer_byte_for_byte(monkeypatch):
    from pathlib import Path

    from headstart.desktop import paths
    exe = r"C:\Users\Pat Smith\AppData\Local\Programs\Headstart\Headstart.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", exe)
    assert paths.sign_in_command() == f'"{exe}" --background'
    iss = (Path(__file__).resolve().parents[1] / "packaging/windows/headstart.iss").read_text()
    assert 'ValueData: """{app}\\{#AppExe}"" --background"' in iss
    assert '#define AppExe "Headstart.exe"' in iss


def test_uninstaller_firewall_cleanup_asks_for_admin_only_when_rules_exist(monkeypatch):
    calls = []
    monkeypatch.setattr(firewall, "rules_present", lambda: False)
    monkeypatch.setattr(firewall, "apply", lambda on, program: calls.append((on, program)))
    assert firewall.remove_if_present() == 0 and calls == []
    monkeypatch.setattr(firewall, "rules_present", lambda: True)
    assert firewall.remove_if_present() == 0 and calls == [(False, "")]

    class ElevationCancelled(Exception):
        pass

    def declined(on, program):
        raise ElevationCancelled()
    monkeypatch.setattr(firewall, "apply", declined)
    assert firewall.remove_if_present() == 1
    monkeypatch.setattr(firewall, "apply", lambda on, program: 1 / 0)
    assert firewall.remove_if_present() == 2
