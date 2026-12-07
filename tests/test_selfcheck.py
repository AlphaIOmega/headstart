"""`headstart doctor` must catch the quiet failures between launchd and the Claude call."""
import json
import os
import plistlib
import sys
import time
from types import SimpleNamespace

import pytest

from headstart import db, llm, pipeline, selfcheck
from headstart.config import ROOT
from headstart.util import iso_in, now_iso


def _plist(home, label=selfcheck.AGENT, path="/usr/bin:/bin", python=None, wd=None):
    d = home / "Library/LaunchAgents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{label}.plist").write_bytes(plistlib.dumps({
        "Label": label, "ProgramArguments": [python or sys.executable, "-m", "headstart", "run"],   # present on any OS
        "WorkingDirectory": wd or str(ROOT), "EnvironmentVariables": {"PATH": path}}))


def _launchctl(loaded=True, pid=4242, exit_=0, started="Thu Nov 12 19:45:06 2099"):
    def run(cmd, **kw):
        if cmd[0] == "launchctl":
            if not loaded:
                return SimpleNamespace(returncode=113, stdout="", stderr="Could not find service")
            body = f'{{\n\t"LastExitStatus" = {exit_};\n' + (f'\t"PID" = {pid};\n' if pid else "") + "};"
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        return SimpleNamespace(returncode=0, stdout=started + "\n", stderr="")       # ps -o lstart=
    return run


def _by_name(rows):
    return {name: (ok, detail) for ok, name, detail in rows}


def _real(cfg):
    cfg["ai"]["engine"] = "claude_code"
    return cfg


# The Claude Code stand-ins below are /bin/sh scripts, and the paths are launchd's: macOS and Linux only.
unix_stand_ins = pytest.mark.skipif(os.name == "nt", reason="shell-script stand-ins for the Claude CLI")


def _fake_claude(folder, flags="--json-schema --tools --system-prompt --model"):
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / "claude"
    f.write_text(f"#!/bin/sh\necho 'Usage: claude {flags}'\n")
    f.chmod(0o755)
    return f


# ---- the engine, as launchd runs it ---------------------------------------------------------------

@unix_stand_ins
def test_engine_checked_with_the_launchagents_path_not_the_terminals(cfg, tmp_path, monkeypatch):
    """The CLI is on the Terminal's PATH but not in the LaunchAgent's: doctor must say FIX."""
    home = tmp_path / "home"
    binary = _fake_claude(tmp_path / "termbin")
    monkeypatch.setenv("PATH", f"{binary.parent}:/usr/bin:/bin")
    monkeypatch.setattr(llm.Path, "home", lambda: home)
    _plist(home, path="/usr/bin:/bin")
    assert llm.find_claude(_real(cfg)) == str(binary)                    # the old check would have passed
    ok, detail = _by_name(selfcheck.engine_rows(cfg, live=False, home=home))["AI engine"]
    assert ok is False and "as launchd runs it" in detail and str(binary) in detail


@unix_stand_ins
def test_engine_live_call_uses_launchd_environment(cfg, tmp_path, monkeypatch):
    home = tmp_path / "home"
    binary = _fake_claude(tmp_path / "agentbin")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-leak")
    monkeypatch.setattr(llm.Path, "home", lambda: home)
    _plist(home, path=f"{binary.parent}:/usr/bin:/bin")
    seen = {}

    class Engine(llm.ClaudeCodeEngine):
        def health(self):
            seen.update(env=self._env(), binary=self.binary)
            return True, "working"

    ok, detail = _by_name(selfcheck.engine_rows(_real(cfg), home=home, engine_factory=Engine))["AI engine"]
    assert ok is True and "as launchd runs it" in detail
    assert seen["binary"] == str(binary) and seen["env"]["PATH"].startswith(str(binary.parent))
    assert seen["env"]["HOME"] == str(home) and "ANTHROPIC_API_KEY" not in seen["env"]


@unix_stand_ins
def test_not_logged_in_under_launchd_is_a_fix_row(cfg, tmp_path, monkeypatch):
    home = tmp_path / "home"
    binary = _fake_claude(tmp_path / "agentbin")
    monkeypatch.setattr(llm.Path, "home", lambda: home)
    _plist(home, path=f"{binary.parent}:/usr/bin:/bin")

    class Engine(llm.ClaudeCodeEngine):
        def health(self):
            return False, "Claude Code is not logged in. Run `claude` in a terminal and use /login."

    ok, detail = _by_name(selfcheck.engine_rows(_real(cfg), home=home, engine_factory=Engine))["AI engine"]
    assert ok is False and "not logged in" in detail and "/login" in detail


@unix_stand_ins
def test_bundled_desktop_cli_and_missing_flags_are_flagged(cfg, tmp_path, monkeypatch):
    home = tmp_path / "home"
    bundled = _fake_claude(home / "Library/Application Support/Claude/claude-code/2.1/x/claude.app/Contents/MacOS",
                           flags="--model")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(llm.Path, "home", lambda: home)
    _plist(home)
    rows = _by_name(selfcheck.engine_rows(_real(cfg), live=False, home=home))
    assert rows["AI engine binary"][0] is False and str(bundled) in rows["AI engine binary"][1]
    assert rows["AI engine flags"][0] is False and "--json-schema" in rows["AI engine flags"][1]


@unix_stand_ins
def test_failed_help_is_not_cached_as_no_flags(tmp_path):
    broken = tmp_path / "claude"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    assert llm._flags(str(broken)) == set() and str(broken) not in llm._flag_cache
    broken.write_text("#!/bin/sh\necho '--json-schema --tools'\n")
    assert "--tools" in llm._flags(str(broken))                          # recovers without a restart


def test_plan_limit_messages_pause_instead_of_burning_retries():
    for text in ("You've hit your monthly spend limit · raise it at https://claude.ai/settings/usage · your 5-hour "
                 "limit resets 9:40am (America/Denver)", "You've hit your 5-hour limit · resets 2:40pm (America/Denver)"):
        assert isinstance(llm._classify(text, {}), llm.LimitReached)
    assert isinstance(llm._classify("Not logged in · Please run /login", {}), llm.EngineUnavailable)
    assert type(llm._classify("the schema did not validate", {})) is llm.EngineError


# ---- the LaunchAgent and the daemon ---------------------------------------------------------------

def test_agent_not_installed_is_a_note(cfg, tmp_path):
    assert selfcheck.agent_rows(cfg, home=tmp_path)[0][0] is None


def test_agent_pointing_at_a_missing_python_or_another_folder(cfg, tmp_path):
    _plist(tmp_path, python="/nope/.venv/bin/python")
    ok, detail = _by_name(selfcheck.agent_rows(cfg, home=tmp_path, run=_launchctl()))["Start at login"]
    assert ok is False and "/nope/.venv/bin/python" in detail
    _plist(tmp_path, wd=str(tmp_path))
    ok, detail = _by_name(selfcheck.agent_rows(cfg, home=tmp_path, run=_launchctl()))["Start at login"]
    assert ok is False and "not this folder" in detail


def test_agent_not_loaded_crashed_or_on_old_code(cfg, tmp_path):
    _plist(tmp_path)
    daemon = lambda **kw: _by_name(selfcheck.agent_rows(cfg, home=tmp_path, run=_launchctl(**kw)))["Daemon"]
    assert daemon(loaded=False)[0] is False and "not loaded" in daemon(loaded=False)[1]
    assert daemon(pid=None, exit_=78)[0] is False and "78" in daemon(pid=None, exit_=78)[1]
    assert daemon()[0] is True
    old = daemon(started="Thu Nov 12 19:45:06 2020")
    assert old[0] is False and "older than the files on disk" in old[1] and "service restart" in old[1]


def test_stale_heartbeat_is_caught(cfg, tmp_path):
    _plist(tmp_path)
    hb = cfg.data_dir / "heartbeat.json"
    hb.write_text(json.dumps({"ts": time.time() - 3600}))
    ok, detail = _by_name(selfcheck.agent_rows(cfg, home=tmp_path, run=_launchctl()))["Scanner heartbeat"]
    assert ok is False and "stale" in detail
    hb.write_text(json.dumps({"ts": time.time() - 30}))
    assert _by_name(selfcheck.agent_rows(cfg, home=tmp_path, run=_launchctl()))["Scanner heartbeat"][0] is True


def test_watchdog_installed_but_not_loaded_is_a_fix(cfg, tmp_path):
    _plist(tmp_path, label=selfcheck.WATCHDOG)
    ok, detail = selfcheck.watchdog_rows(cfg, home=tmp_path, run=_launchctl(loaded=False))[0][:1] + \
        (selfcheck.watchdog_rows(cfg, home=tmp_path, run=_launchctl(loaded=False))[0][2],)
    assert ok is False and "not loaded" in detail
    assert selfcheck.watchdog_rows(cfg, home=tmp_path, run=_launchctl())[0][0] is False        # never checked in
    (cfg.data_dir / "watchdog.json").write_text(json.dumps({"checked": time.time() - 60}))
    assert selfcheck.watchdog_rows(cfg, home=tmp_path, run=_launchctl())[0][0] is True


# ---- the AI lanes: alive scanner, dead AI ---------------------------------------------------------

def _call(ok=1, minutes_ago=1, error=None):
    db.insert("llm_calls", {"ts": iso_in(minutes=-minutes_ago), "purpose": "score", "model": "haiku",
                            "ok": ok, "error": error})


def test_stuck_ai_queue_is_caught_while_the_scanner_is_healthy(cfg):
    _call(minutes_ago=300)
    db.x("INSERT INTO tasks (kind, status, created_at) VALUES ('score', 'queued', ?)", (iso_in(minutes=-90),))
    ok, detail = _by_name(selfcheck.lane_rows(cfg))["AI queue"]
    assert ok is False and "1 AI task(s) ready" in detail and "stuck" in detail


def test_healthy_queue_and_fresh_database(cfg):
    assert _by_name(selfcheck.lane_rows(cfg))["AI queue"][0] is None      # no real call yet: a note, not ok
    _call()
    db.x("INSERT INTO tasks (kind, status, created_at) VALUES ('score', 'queued', ?)", (now_iso(),))
    assert _by_name(selfcheck.lane_rows(cfg))["AI queue"][0] is True


def test_paused_engine_errors_and_abandoned_tasks_are_shown(cfg):
    for _ in range(3):
        _call(ok=0, error="Not logged in · Please run /login")
    pipeline.mark_engine_down(cfg, "Claude Code is not logged in.", 15, "engine")
    db.x("INSERT INTO tasks (kind, status, created_at, finished_at, error) VALUES ('draft', 'failed', ?, ?, ?)",
         (now_iso(), now_iso(), "timed out after 420s"))
    rows = _by_name(selfcheck.lane_rows(cfg))
    assert rows["AI paused"][0] is False and "not logged in" in rows["AI paused"][1]
    assert rows["AI errors (24 h)"][0] is False and "3 failed, 0 worked" in rows["AI errors (24 h)"][1]
    assert rows["Tasks given up (24 h)"][0] is False and "timed out" in rows["Tasks given up (24 h)"][1]


def test_daily_cap_is_shown_before_and_after_it_bites(cfg):
    cfg["ai"]["daily_call_limit"] = 5
    for _ in range(4):
        _call(minutes_ago=0)
    assert _by_name(selfcheck.lane_rows(cfg))["AI daily cap"][0] is True
    _call(minutes_ago=0)
    ok, detail = _by_name(selfcheck.lane_rows(cfg))["AI daily cap"]
    assert ok is False and "paused until midnight" in detail


def test_doctor_prints_the_launchd_rows(cfg, monkeypatch):
    from click.testing import CliRunner
    from headstart import cli
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(selfcheck, "agent_state", lambda label, run=None: None)
    r = CliRunner().invoke(cli.main, ["doctor", "--no-ai"])
    assert "AI engine" in r.output and "AI queue" in r.output and "Outside check" in r.output
