"""The Mac app's engine side: Keychain-key secrets (kc:v1), the control pipes, a real engine run under them,
first-run browser choice, the Chromium download, and the doctor/service rules inside the app. The Swift app
itself is checked by packaging/macos (core checks and test-app.sh)."""
import base64
import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from headstart import browser, secretbox
from headstart import onboarding as ob
from headstart.desktop import control, engine, macsecrets, paths, prefs

mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="CommonCrypto and the Mac app exist only on macOS")
# Pure logic that still leans on Unix: select() on pipes, ":"-joined paths, Playwright's Mac driver layout.
# Runs on macOS and Linux CI; Windows has its own app and never takes these paths.
not_windows = pytest.mark.skipif(sys.platform == "win32", reason="Unix pipes, paths and driver layout")
KEY = bytes(range(32))


@pytest.fixture()
def mac_app(monkeypatch):
    """This process as the Mac app's engine, with the settings key installed."""
    monkeypatch.setenv("HEADSTART_APP", "mac")
    macsecrets.set_key(KEY)
    yield
    macsecrets.set_key(None)


# ---- the cipher ----------------------------------------------------------------------------------------

def test_hkdf_matches_rfc5869_test_case_3():
    okm = macsecrets._hkdf(bytes([0x0b] * 22), b"", 42)
    assert okm.hex() == ("8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d"
                         "9d201395faa4b61a96c8")


@mac_only
def test_aes_matches_nist_sp800_38a_cbc_aes256():
    key = bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4")
    iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    ct = macsecrets._aes_cbc(macsecrets._ENCRYPT, key, iv, bytes.fromhex("6bc1bee22e409f96e93d7e117393172a"))
    assert ct[:16].hex() == "f58c4c04d6e5f1ba779eabfb5f7bfbd6" and len(ct) == 32, "one block plus PKCS7 padding"
    assert macsecrets._aes_cbc(macsecrets._DECRYPT, key, iv, ct).hex() == "6bc1bee22e409f96e93d7e117393172a"


@mac_only
def test_seal_round_trip_with_fresh_iv_each_time(mac_app):
    plain = "sk-ant-api03-ünïcode-✓-" + "x" * 300
    a, b = macsecrets.seal(plain), macsecrets.seal(plain)
    assert a.startswith("kc:v1:") and a != b and "sk-ant" not in a
    assert macsecrets.unseal(a) == plain and macsecrets.unseal(b) == plain
    assert macsecrets.unseal("plain text") == "plain text", "unsealed values pass through"


@mac_only
def test_unseal_refuses_other_keys_and_any_change(mac_app):
    good = macsecrets.seal("secret-value")
    raw = bytearray(base64.b64decode(good[6:]))
    for i in (0, 16, len(raw) - 1):                       # IV, ciphertext, tag
        bad = bytearray(raw)
        bad[i] ^= 1
        with pytest.raises(ValueError):
            macsecrets.unseal("kc:v1:" + base64.b64encode(bytes(bad)).decode())
    for broken in ("kc:v1:%%%", "kc:v1:" + base64.b64encode(raw[:40]).decode(), "kc:v1:"):
        with pytest.raises(ValueError):
            macsecrets.unseal(broken)
    macsecrets.set_key(bytes(32))
    with pytest.raises(ValueError):
        macsecrets.unseal(good)


def test_without_a_key_nothing_seals_or_unseals():
    macsecrets.set_key(None)
    with pytest.raises(macsecrets.Unavailable):
        macsecrets.seal("x")
    with pytest.raises(macsecrets.Unavailable):
        macsecrets.unseal("kc:v1:AAAA")
    with pytest.raises(ValueError):
        macsecrets.set_key(b"short")


@pytest.mark.parametrize("text,ok", [("ab" * 32, True), ("AB" * 32, False), ("ab" * 31, False), ("zz" * 32, False),
                                     ("", False), (" " + "ab" * 32 + "\n", True)])
def test_settings_key_text_is_64_lowercase_hex(text, ok):
    if ok:
        assert macsecrets.decode_key(text) == bytes.fromhex("ab" * 32)
    else:
        with pytest.raises(ValueError):
            macsecrets.decode_key(text)


# ---- settings files in the Mac app ----------------------------------------------------------------------

@mac_only
def test_settings_file_holds_only_sealed_secrets_and_loads_back(mac_app, cfg):
    from headstart import config as _config
    ob.save_settings(cfg, {"ai": {"api_key": "sk-live-123"}, "dashboard": {"password": "pw-abc"}})
    raw = cfg.config_file.read_text(encoding="utf-8")
    assert "sk-live-123" not in raw and "pw-abc" not in raw and raw.count("kc:v1:") >= 2
    assert (cfg.config_file.stat().st_mode & 0o777) == 0o600
    loaded = _config.load_config(path=cfg.config_file, fresh=True)
    assert loaded["ai"]["api_key"] == "sk-live-123" and loaded["dashboard"]["password"] == "pw-abc"


@mac_only
def test_without_the_key_a_save_never_erases_or_exposes_a_secret(mac_app, cfg, caplog):
    from headstart import config as _config
    ob.save_settings(cfg, {"ai": {"api_key": "sk-live-123"}})
    sealed_before = yaml.safe_load(cfg.config_file.read_text())["ai"]["api_key"]
    macsecrets.set_key(None)                               # Terminal tool, or the Keychain refused
    loaded = _config.load_config(path=cfg.config_file, fresh=True)
    assert loaded["ai"]["api_key"] == "", "reads as blank"
    assert "ai.api_key" in caplog.text and "sk-live" not in caplog.text
    ob.save_settings(loaded, {"dashboard": {"port": 9001}})  # an unrelated change
    data = yaml.safe_load(cfg.config_file.read_text())
    assert data["dashboard"]["port"] == 9001 and data["ai"]["api_key"] == sealed_before, "kept exactly as stored"
    with pytest.raises(secretbox.SecretsUnavailable):
        ob.save_settings(loaded, {"ai": {"api_key": "sk-new-456"}})
    assert "sk-new-456" not in cfg.config_file.read_text(), "a new secret is never written in plain text"
    macsecrets.set_key(KEY)
    assert _config.load_config(path=cfg.config_file, fresh=True)["ai"]["api_key"] == "sk-live-123"


@mac_only
def test_plain_secrets_from_a_source_install_get_sealed_once_the_key_is_there(monkeypatch, cfg):
    cfg.config_file.write_text(yaml.safe_dump({"ai": {"api_key": "sk-plain-1"}}))
    monkeypatch.setenv("HEADSTART_APP", "mac")
    macsecrets.set_key(None)
    ob.save_settings(cfg, {"dashboard": {"port": 9002}})   # no key: an existing plain value is left as it was
    assert yaml.safe_load(cfg.config_file.read_text())["ai"]["api_key"] == "sk-plain-1"
    macsecrets.set_key(KEY)
    try:
        ob.save_settings(cfg, {"dashboard": {"port": 9003}})
        assert yaml.safe_load(cfg.config_file.read_text())["ai"]["api_key"].startswith("kc:v1:")
    finally:
        macsecrets.set_key(None)


def test_keep_unreadable_also_protects_windows_values(cfg, monkeypatch):
    """The same rule for a DPAPI value read on a system that cannot decrypt it."""
    stored = {"ai": {"api_key": "dpapi:v1:AAAA"}, "dashboard": {"port": 1}}
    out = secretbox.keep_unreadable({"ai": {"api_key": ""}, "dashboard": {"port": 2}}, stored, {"dashboard": {"port": 2}})
    if os.name != "nt":
        assert out["ai"]["api_key"] == "dpapi:v1:AAAA" and out["dashboard"]["port"] == 2
    changed = secretbox.keep_unreadable({"ai": {"api_key": "new"}}, stored, {"ai": {"api_key": "new"}})
    assert changed["ai"]["api_key"] == "new", "a secret the person just set wins"


# ---- control pipes ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,ok", [(b'{"cmd":"stop"}', True), (b"[1,2]", False), (b"not json", False),
                                    (b"\xff\xfe", False), (b'"text"', False), (b"{}", True),
                                    (b'{"a":"' + b"x" * control.MAX_LINE + b'"}', False)])
def test_parse_line(raw, ok):
    assert (control.parse_line(raw) is not None) == ok


def _pipes():
    r1, w1 = os.pipe()                                     # app → engine
    r2, w2 = os.pipe()                                     # engine → app
    return os.fdopen(r1, "rb"), os.fdopen(w1, "wb", buffering=0), os.fdopen(r2, "rb"), os.fdopen(w2, "wb", buffering=0)


def _events(stream, n, timeout=10):
    out, deadline = [], time.monotonic() + timeout
    while len(out) < n and time.monotonic() < deadline:
        if select.select([stream], [], [], 0.2)[0]:
            line = stream.readline()
            if not line:
                break
            out.append(json.loads(line))
    return out


@not_windows
def test_channel_reads_the_key_then_runs_commands_and_stops_on_eof():
    import threading
    ein, app_out, app_in, eout = _pipes()
    eof = threading.Event()
    calls = []
    ch = control.Channel(ein, eout, {"echo": lambda m: calls.append(m) or {"v": m.get("v")},
                                     "boom": lambda m: 1 / 0}, on_eof=eof.set)
    app_out.write(json.dumps({"key": "ab" * 32}).encode() + b"\n")
    assert ch.read_key(timeout=5) == (bytes.fromhex("ab" * 32), True)
    ch.start()
    app_out.write(b"garbage\n" + b"x" * (control.MAX_LINE + 50) + b"\n")   # dropped, channel keeps going
    app_out.write(b'{"cmd":"echo","id":1,"v":"hi"}\n{"cmd":"nope","id":2}\n{"cmd":"boom","id":3}\n'
                  b'{"cmd":"echo","v":"no id"}\n')
    got = {e["id"]: e for e in _events(app_in, 3)}
    assert got[1] == {"event": "reply", "id": 1, "ok": True, "v": "hi"}
    assert got[2]["ok"] is False and got[2]["error"] == "unknown command"
    assert got[3]["ok"] is False and "division" in got[3]["error"]
    app_out.close()                                         # the app goes away
    assert eof.wait(5), "end of file stops the engine"
    assert len(calls) == 2


@pytest.mark.parametrize("first,expect", [(b'{"key": null}\n', (None, True)), (b'{"key": "nothex"}\n', (None, True)),
                                          (b"not json\n", (None, True)), (b"", (None, False))])
def test_channel_key_line_variants(first, expect):
    ein, app_out, _app_in, eout = _pipes()
    ch = control.Channel(ein, eout, {}, on_eof=lambda: None)
    if first:
        app_out.write(first)
    else:
        app_out.close()
    assert ch.read_key(timeout=5) == expect


def test_channel_starts_without_a_key_when_the_app_is_silent():
    ein, _app_out, _app_in, eout = _pipes()
    ch = control.Channel(ein, eout, {}, on_eof=lambda: None)
    t = time.monotonic()
    assert ch.read_key(timeout=0.5) == (None, True) and time.monotonic() - t < 3


@mac_only
def test_mac_engine_end_to_end(tmp_path):
    from headstart.desktop.supervisor import check_health
    env = {**os.environ, "HEADSTART_HOME": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    env.pop("HEADSTART_APP", None)
    r_ev, w_ev = os.pipe()
    # Put the event pipe on descriptor 3 in the child, as the Swift app does.
    code = (f"import os, sys; os.dup2({w_ev}, 3); os.close({w_ev}); "
            "from headstart.desktop.main import main; sys.exit(main(['--engine', '--control']))")
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, pass_fds=(w_ev,), env=env, start_new_session=True)
    os.close(w_ev)
    events = os.fdopen(r_ev, "rb")
    try:
        assert os.getpgid(proc.pid) == proc.pid, "the engine leads its own process group"
        proc.stdin.write(json.dumps({"key": KEY.hex()}).encode() + b"\n")
        proc.stdin.flush()
        ev = _events(events, 1, timeout=90)
        assert ev and ev[0]["event"] == "listening", (ev, proc.stderr.read1(4000) if proc.poll() is not None else "")
        port, instance = ev[0]["port"], ev[0]["instance"]
        assert ev[0]["phone"] is False and ev[0]["public_url"] == f"http://127.0.0.1:{port}"
        assert check_health(port, instance)
        proc.stdin.write(b'{"cmd":"entry_key","id":7}\n')
        proc.stdin.flush()
        reply = _events(events, 1)[0]
        assert reply["id"] == 7 and reply["ok"] and len(reply["key"]) >= 20
        raw = (tmp_path / "config" / "config.yaml").read_text()
        data = yaml.safe_load(raw)
        assert data["dashboard"]["password"].startswith("kc:v1:"), "first run sealed the password"
        assert data["notify"]["ntfy"]["topic"].startswith("kc:v1:")
        assert (tmp_path.stat().st_mode & 0o777) == 0o700
        proc.stdin.close()                                  # the app quits or dies
        assert proc.wait(30) == 0
        assert engine.read_runtime(tmp_path) is None
        assert _events(events, 1, timeout=2) == [{"event": "stopping"}]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        events.close()


@mac_only
def test_mac_engine_refuses_to_run_without_the_app(tmp_path):
    env = {**os.environ, "HEADSTART_HOME": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    r = subprocess.run([sys.executable, "-m", "headstart.desktop", "--engine"], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 2 and "Headstart app" in r.stderr
    assert not (tmp_path / "config" / "config.yaml").exists()


# ---- phone access URL, first run, browser ----------------------------------------------------------------

def test_phone_url_keeps_names_and_rebuilds_addresses(monkeypatch):
    import headstart.cli
    monkeypatch.setattr(headstart.cli, "_lan_ip", lambda: "192.168.1.20")
    assert engine.phone_url("https://mac.tail1234.ts.net", 8766) == "https://mac.tail1234.ts.net"
    assert engine.phone_url("http://192.168.1.5:8765", 8766) == "http://192.168.1.20:8766"
    assert engine.phone_url("", 8770) == "http://192.168.1.20:8770"
    assert engine.phone_url("http://localhost:8765", 8766) == "http://192.168.1.20:8766"
    assert engine.phone_url("http://[::1", 8766) == "http://192.168.1.20:8766"


@pytest.mark.parametrize("present,expect", [({"/Applications/Google Chrome.app"}, "chrome"),
                                            ({"/Applications/Microsoft Edge.app"}, "msedge"),
                                            ({"/Applications/Google Chrome.app", "/Applications/Microsoft Edge.app"}, "chrome"),
                                            (set(), "")])
def test_mac_first_run_browser_choice(present, expect):
    assert prefs.default_browser_channel("darwin", exists=lambda p: p in present) == expect
    assert prefs.default_browser_channel("win32", exists=lambda p: False) == "msedge"


def test_browser_status_offers_the_download_only_in_the_mac_app(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.delenv("HEADSTART_APP", raising=False)
    assert browser.status({"apply": {"browser_channel": ""}})["offer"] is False
    monkeypatch.setenv("HEADSTART_APP", "mac")
    assert browser.status({"apply": {"browser_channel": ""}})["offer"] is True
    assert browser.status({"apply": {"browser_channel": "chrome"}})["offer"] is False
    (tmp_path / "chromium-1200").mkdir()
    (tmp_path / "chromium-1200" / "INSTALLATION_COMPLETE").write_text("")
    assert browser.status({"apply": {"browser_channel": ""}})["offer"] is False


@not_windows
def test_browser_download_runs_the_bundled_driver_once(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setenv("HEADSTART_APP", "mac")
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    seen = []

    def fake_run(cmd, env, **kw):
        seen.append((cmd, env["PLAYWRIGHT_BROWSERS_PATH"], kw.get("stdin")))
        time.sleep(0.3)
        d = tmp_path / "chromium-1"
        d.mkdir()
        (d / "INSTALLATION_COMPLETE").write_text("")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    browser._job.update(state="idle", error="")
    assert browser.start_install(run=fake_run) is True
    assert browser.start_install(run=fake_run) is False, "one download at a time"
    for _ in range(50):
        if browser._job["state"] != "running":
            break
        time.sleep(0.1)
    assert browser._job["state"] == "done" and len(seen) == 1
    cmd, where, stdin = seen[0]
    assert cmd[-2:] == ["install", "chromium"] and where == str(tmp_path) and stdin == subprocess.DEVNULL


@not_windows
def test_browser_download_failure_is_reported(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setenv("HEADSTART_APP", "mac")
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    browser._job.update(state="idle", error="")
    browser.start_install(run=lambda cmd, env, **kw: subprocess.CompletedProcess(cmd, 1, "", "net::ERR_INTERNET_DISCONNECTED"))
    for _ in range(50):
        if browser._job["state"] != "running":
            break
        time.sleep(0.1)
    assert browser._job["state"] == "failed" and "ERR_INTERNET" in browser._job["error"]


# ---- paths, doctor and service inside the app ----------------------------------------------------------------

@not_windows
def test_mac_path_puts_tool_folders_first_once():
    home = os.path.expanduser("~")
    out = paths.mac_path(f"/usr/bin:/opt/homebrew/bin:/bin:{home}/.local/bin").split(":")
    assert out[0] == f"{home}/.local/bin" and out[1] == "/opt/homebrew/bin"
    assert out.count("/opt/homebrew/bin") == 1 and out[-2:] == ["/usr/bin", "/bin"]


@mac_only
def test_prepare_on_mac(monkeypatch, tmp_path):
    for k in ("HEADSTART_HOME", "HEADSTART_APP", "PATH", "PLAYWRIGHT_BROWSERS_PATH", "HEADSTART_CONFIG"):
        monkeypatch.setenv(k, os.environ.get(k, ""))
    home = paths.prepare(tmp_path / "Headstart")
    assert os.environ["HEADSTART_APP"] == "mac" and os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(home / "browsers")
    assert (home / "config").is_dir() and (home / "data").is_dir() and not (home / "webview").exists()
    assert (home.stat().st_mode & 0o777) == 0o700


def test_in_the_mac_app_doctor_never_reads_launch_agents(cfg, monkeypatch, tmp_path):
    from headstart import selfcheck, service
    monkeypatch.setenv("HEADSTART_APP", "mac")
    monkeypatch.setattr(selfcheck, "agent_plist", lambda *a, **k: pytest.fail("read a LaunchAgent"))
    rows = selfcheck.agent_rows(cfg)
    assert rows[0][1] == "Headstart app"
    assert service.install(cfg) == [service.APP_MANAGED] and service.control("restart")[0] is False
    assert "menu bar" in service.restart_hint()
