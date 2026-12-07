"""Starting AI command-line tools safely on Windows: no console windows, UTF-8 both ways, and nothing that
cmd.exe could reinterpret when the tool is an npm .cmd shim."""
import json
import subprocess
import types

import pytest

from headstart import db, llm, util
from headstart.config import make_config

SCHEMA = {"type": "object", "properties": {"fit": {"type": "integer"}}, "required": ["fit"]}
HELP = "--tools --system-prompt --json-schema --no-session-persistence --effort --output-format --model"


@pytest.fixture()
def cfg(tmp_path):
    c = make_config({"ai": {"timeout_seconds": 20}, "paths": {"data": str(tmp_path / "data")}})
    db.init(c.db_path)
    return c


@pytest.fixture()
def calls(monkeypatch):
    seen = []

    def fake_run(cmd, **kw):
        seen.append({"cmd": cmd, **kw})
        if cmd[-1] == "--help":
            return types.SimpleNamespace(stdout=HELP, stderr="", returncode=0)
        body = {"result": "", "structured_output": {"fit": 7}, "total_cost_usd": 0}
        return types.SimpleNamespace(stdout=json.dumps(body), stderr="", returncode=0)

    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    llm._flag_cache.clear()
    return seen


def _engine(cfg, binary):
    e = llm.ClaudeCodeEngine(cfg)
    e.binary_override = binary
    return e


def test_batch_and_safety_helpers():
    assert util.is_batch_file(r"C:\Users\Pat\AppData\Roaming\npm\claude.cmd")
    assert util.is_batch_file("X.BAT") and not util.is_batch_file(r"C:\x\claude.exe") and not util.is_batch_file(None)
    assert util.batch_safe(["-p", "--model", "claude-sonnet-4.5", "--tools", "", r"C:\Users\Pat Example\x.txt"])
    for bad in ('{"a": 1}', "a&b", "a|b", "50%", "x^y", "a<b", "a>b", "line\nbreak", 'say "hi"', None):
        assert not util.batch_safe(["ok", bad]), bad


def test_no_window_flag_only_on_windows():
    import os
    if os.name == "nt":
        assert util.no_window() == {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        assert util.no_window() == {}


def test_native_claude_gets_schema_and_system_prompt_as_arguments(cfg, calls):
    out = _engine(cfg, "/usr/local/bin/claude").call("score", "POSTING TEXT", SCHEMA, model="haiku")
    assert out == {"fit": 7}
    run = calls[-1]
    assert "--json-schema" in run["cmd"] and "--system-prompt" in run["cmd"]
    assert run["input"] == "POSTING TEXT"
    assert run["encoding"] == "utf-8" and run["errors"] == "replace"


def test_npm_claude_shim_gets_long_texts_through_stdin_only(cfg, calls):
    out = _engine(cfg, r"C:\Users\Pat\AppData\Roaming\npm\claude.cmd").call("score", "Café & co. <b>50%</b>", SCHEMA,
                                                                           model="haiku")
    assert out == {"fit": 7}
    run = calls[-1]
    assert "--json-schema" not in run["cmd"] and "--system-prompt" not in run["cmd"]
    assert util.batch_safe(run["cmd"][1:]), run["cmd"]
    assert run["input"].startswith(llm.SYSTEM_PROMPT) and "Café & co." in run["input"]
    assert json.dumps(SCHEMA) in run["input"]


def test_npm_claude_shim_refuses_an_unsafe_model_name(cfg, calls):
    with pytest.raises(llm.EngineUnavailable, match=r"\.cmd file"):
        _engine(cfg, r"C:\npm\claude.cmd").call("score", "x", SCHEMA, model="evil&calc")
    assert all(c["cmd"][-1] == "--help" for c in calls), "nothing but --help was run"


def test_other_cli_tools_refuse_unsafe_arguments_through_a_shim(cfg, calls):
    e = llm.GeminiCliEngine(cfg)
    with pytest.raises(llm.EngineUnavailable, match=r"\.cmd file"):
        e._run([r"C:\npm\gemini.cmd", "-p", "x", "--model", 'm"&calc'], "prompt")
    assert calls == []
    e._run([r"C:\npm\gemini.cmd", "-p", "Do the task given above and answer with the JSON object only.",
            "--output-format", "json"], "prompt")
    assert calls[-1]["encoding"] == "utf-8"
