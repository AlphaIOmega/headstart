"""Every AI connection, exercised against a stand-in server or a stand-in command-line tool.

None of this proves a real provider behaves as documented: it proves Headstart sends what the
documentation asks for, reads the documented reply shape, checks the answer against the schema, and
turns failures into the three error classes the worker understands.
"""
import json
import os
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from headstart import db, llm, schema
from headstart.config import make_config

SCHEMA = {"type": "object", "required": ["score", "one_line"],
          "properties": {"score": {"type": "integer", "minimum": 0, "maximum": 100},
                         "one_line": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}}}
GOOD = {"score": 71, "one_line": "fits"}


class Stand(BaseHTTPRequestHandler):
    """One handler for all four HTTP shapes. `server.script` decides what each call returns."""

    def log_message(self, *a):
        pass

    def _send(self, status, obj):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.seen.append(("GET", self.path, {k.lower(): v for k, v in self.headers.items()}, None))
        if self.path.startswith("/v1/models") and "anthropic-version" in self.headers:
            return self._send(200, {"data": [{"type": "model", "id": "claude-haiku-5-5", "display_name": "Claude Haiku 5.5", "created_at": "2026-01-01T00:00:00Z"},
                                             {"type": "model", "id": "claude-opus-5-5", "display_name": "Claude Opus 5.5", "created_at": "2026-01-01T00:00:00Z"},
                                             {"type": "model", "id": "claude-sonnet-5-5", "display_name": "Claude Sonnet 5.5", "created_at": "2026-01-01T00:00:00Z"}],
                                    "has_more": False, "first_id": "claude-haiku-5-5", "last_id": "claude-sonnet-5-5"})
        if self.path.startswith("/v1/models"):
            return self._send(200, {"data": [{"id": "gpt-9"}, {"id": "gpt-9-mini"}, {"id": "text-embedding-9"}]})
        if self.path.startswith("/api/tags"):
            return self._send(200, {"models": [{"name": "llama9:8b", "details": {"parameter_size": "8B"}},
                                               {"name": "nomic-embed-text"}]})
        if self.path.startswith("/models"):
            return self._send(200, {"models": [
                {"name": "models/gemini-9-pro", "displayName": "Gemini 9 Pro", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-9-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/embedding-9", "supportedGenerationMethods": ["embedContent"]}]})
        self._send(404, {"error": "no such path"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        self.server.seen.append(("POST", self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        status, obj = self.server.script(self.path, body, self.headers)
        self._send(status, obj)


@pytest.fixture()
def stand():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stand)
    srv.seen = []
    srv.script = lambda path, body, headers: (500, {"error": "no script"})
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    srv.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield srv
    srv.shutdown()


def cfg_for(tmp_path, **ai):
    c = make_config({"ai": {"timeout_seconds": 20, **ai}, "paths": {"data": str(tmp_path / "data")}})
    db.init(c.db_path)
    return c


def last_call():
    return db.q1("SELECT * FROM llm_calls ORDER BY id DESC LIMIT 1")


# ---- schema checks ---------------------------------------------------------------------------------

def test_schema_problems_and_coerce():
    assert schema.problems(GOOD, SCHEMA) == []
    assert "answer.one_line is missing" in schema.problems({"score": 5}, SCHEMA)
    assert any("above 100" in p for p in schema.problems({"score": 500, "one_line": "x"}, SCHEMA))
    assert any("should be integer" in p for p in schema.problems({"score": "high", "one_line": "x"}, SCHEMA))
    fixed = schema.coerce({"score": "71", "one_line": "x", "tags": "solo"}, SCHEMA)
    assert fixed == {"score": 71, "one_line": "x", "tags": ["solo"]}
    assert schema.coerce({"score": 7.0, "one_line": "x", "tags": None}, SCHEMA) == {"score": 7, "one_line": "x"}


def test_strict_schema_closes_objects_and_refuses_open_ones():
    s = schema.strict(SCHEMA)
    assert s["additionalProperties"] is False and "minimum" not in s["properties"]["score"]
    assert "minimum" in SCHEMA["properties"]["score"], "the original is not touched"
    assert schema.strict({"type": "object", "properties": {"identity": {"type": "object"}}}) is None


def test_every_headstart_schema_is_understood_by_the_checker():
    """A keyword the checker ignores would be a rule nobody enforces on non-Claude engines."""
    from headstart import prompts, prompts_more
    known = {"type", "properties", "required", "items", "enum", "minimum", "maximum", "description"}

    def walk(s, where):
        assert set(s) <= known, f"{where} uses {set(s) - known}"
        for k, sub in (s.get("properties") or {}).items():
            walk(sub, f"{where}.{k}")
        if isinstance(s.get("items"), dict):
            walk(s["items"], where + "[]")
    for mod in (prompts, prompts_more):
        for name in dir(mod):
            if name.endswith("_SCHEMA"):
                walk(getattr(mod, name), name)


# ---- tiers and labels ------------------------------------------------------------------------------

def test_tier_names_map_to_the_connected_providers_models(tmp_path):
    c = cfg_for(tmp_path, engine="claude_code")
    e = llm.make_engine(c)
    assert (e.model_for("haiku"), e.model_for("opus"), e.model_for("balanced")) == ("haiku", "opus", "sonnet")
    c = cfg_for(tmp_path, engine="anthropic", api_key="k")
    assert llm.make_engine(c).model_for("opus") == "claude-opus-5-5"
    c = cfg_for(tmp_path, engine="openai", api_key="k", tiers={"fast": "gpt-9-mini", "strong": "gpt-9"})
    e = llm.make_engine(c)
    assert e.model_for("haiku") == "gpt-9-mini" and e.model_for("strong") == "gpt-9"
    assert e.model_for("some-exact-model") == "some-exact-model"


@pytest.mark.parametrize("engine,label", [("claude_code", "Claude"), ("anthropic", "Claude"), ("openai", "ChatGPT"),
                                          ("codex_cli", "ChatGPT"), ("gemini", "Gemini"), ("gemini_cli", "Gemini"),
                                          ("ollama", "Local AI"), ("lmstudio", "Local AI")])
def test_label_follows_the_connection(tmp_path, engine, label):
    assert llm.engine_label(cfg_for(tmp_path, engine=engine)) == label


def test_label_can_be_overridden_and_nothing_connected_is_plain(tmp_path):
    assert llm.engine_label(cfg_for(tmp_path, engine="ollama", label="Qwen")) == "Qwen"
    c = cfg_for(tmp_path, engine="")
    assert llm.engine_label(c) == "AI"
    with pytest.raises(llm.EngineUnavailable):
        llm.build_engine(c).call("score", "p", SCHEMA)


def test_router_switches_engine_when_settings_change(tmp_path):
    c = cfg_for(tmp_path, engine="mock")
    r = llm.build_engine(c)
    assert r.name == "mock"
    c["ai"]["engine"] = "ollama"
    assert r.name == "ollama" and r.label == "Local AI"


# ---- OpenAI-compatible -----------------------------------------------------------------------------

def openai_reply(obj, **extra):
    return {"choices": [{"message": {"role": "assistant", "content": json.dumps(obj)}, "finish_reason": "stop", **extra}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 80}}


def test_openai_sends_key_schema_and_reads_tokens(tmp_path, stand):
    stand.script = lambda p, b, h: (200, openai_reply(GOOD))
    c = cfg_for(tmp_path, engine="openai", api_key="sk-test", base_url=stand.url + "/v1",
                tiers={"fast": "gpt-9-mini"}, prices={"gpt-9-mini": [1.0, 4.0]})
    out = llm.build_engine(c).call("score", "Judge this.", SCHEMA, model="haiku", job_id=None)
    assert out == GOOD
    _, path, headers, body = stand.seen[-1]
    assert path == "/v1/chat/completions" and headers["authorization"] == "Bearer sk-test"
    assert body["model"] == "gpt-9-mini" and body["response_format"]["type"] == "json_schema"
    assert body["messages"][0]["role"] == "system" and "Judge this." in body["messages"][1]["content"]
    row = last_call()
    assert (row["provider"], row["tokens_in"], row["tokens_out"], row["ok"]) == ("openai", 1200, 80, 1)
    assert row["cost_usd"] == pytest.approx((1200 * 1.0 + 80 * 4.0) / 1e6)


def test_openai_steps_down_when_the_server_does_not_know_json_schema(tmp_path, stand):
    def script(path, body, headers):
        kind = (body.get("response_format") or {}).get("type")
        return (400, {"error": {"message": "unknown response_format"}}) if kind == "json_schema" else (200, openai_reply(GOOD))
    stand.script = script
    c = cfg_for(tmp_path, engine="lmstudio", base_url=stand.url + "/v1", tiers={"fast": "local-model"})
    e = llm.build_engine(c)
    assert e.call("score", "p", SCHEMA, model="haiku") == GOOD
    assert [b["response_format"]["type"] for _, _, _, b in stand.seen] == ["json_schema", "json_object"]
    e.call("score", "p", SCHEMA, model="haiku")
    assert stand.seen[-1][3]["response_format"]["type"] == "json_object", "the working mode is remembered"
    assert "authorization" not in stand.seen[-1][2], "a local server gets no key"
    assert last_call()["cost_usd"] is None, "local models cost nothing"


def test_bad_shape_gets_one_repair_round_then_fails(tmp_path, stand):
    answers = [{"score": "very high"}, GOOD]
    stand.script = lambda p, b, h: (200, openai_reply(answers.pop(0)))
    c = cfg_for(tmp_path, engine="openai", api_key="k", base_url=stand.url + "/v1", tiers={"fast": "m"})
    assert llm.build_engine(c).call("score", "p", SCHEMA, model="haiku") == GOOD
    assert "rejected by a validator" in stand.seen[-1][3]["messages"][1]["content"]
    assert last_call()["tokens_in"] == 2400, "both rounds are counted in one logged call"

    stand.script = lambda p, b, h: (200, openai_reply({"score": 400, "one_line": "x"}))
    with pytest.raises(llm.EngineError, match="did not fit"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")
    assert last_call()["ok"] == 0


def test_thinking_text_and_code_fences_around_json_are_tolerated(tmp_path, stand):
    text = "<think>The {role} looks fine.</think>\n```json\n" + json.dumps(GOOD) + "\n```"
    stand.script = lambda p, b, h: (200, {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})
    c = cfg_for(tmp_path, engine="lmstudio", base_url=stand.url + "/v1", tiers={"fast": "m"})
    assert llm.build_engine(c).call("score", "p", SCHEMA, model="haiku") == GOOD


@pytest.mark.parametrize("status,body,exc", [
    (401, {"error": {"message": "Incorrect API key"}}, llm.EngineUnavailable),
    (429, {"error": {"message": "Rate limit reached"}}, llm.LimitReached),
    (402, {"error": {"message": "insufficient_quota"}}, llm.LimitReached),
    (404, {"error": {"message": "The model `m` does not exist", "code": "model_not_found"}}, llm.EngineUnavailable),
    (503, {"error": {"message": "overloaded"}}, llm.EngineError),
])
def test_http_failures_become_the_right_error(tmp_path, stand, status, body, exc):
    stand.script = lambda p, b, h: (status, body)
    c = cfg_for(tmp_path, engine="openai", api_key="k", base_url=stand.url + "/v1", tiers={"fast": "m"})
    with pytest.raises(exc) as info:
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")
    assert type(info.value) is exc
    assert "sk-" not in str(info.value)


def test_cut_off_and_refused_answers_fail(tmp_path, stand):
    c = cfg_for(tmp_path, engine="openai", api_key="k", base_url=stand.url + "/v1", tiers={"fast": "m"})
    stand.script = lambda p, b, h: (200, {"choices": [{"message": {"content": '{"score": 7'}, "finish_reason": "length"}]})
    with pytest.raises(llm.EngineError, match="cut off"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")
    stand.script = lambda p, b, h: (200, {"choices": [{"message": {"content": None, "refusal": "no"}, "finish_reason": "stop"}]})
    with pytest.raises(llm.EngineError, match="declined"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")


def test_missing_key_or_model_says_so_without_calling(tmp_path, stand):
    c = cfg_for(tmp_path, engine="openai", base_url=stand.url + "/v1", tiers={"fast": "m"})
    with pytest.raises(llm.EngineUnavailable, match="No OpenAI API key"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")
    c = cfg_for(tmp_path, engine="openai", api_key="k", base_url=stand.url + "/v1")
    with pytest.raises(llm.EngineUnavailable, match="No OpenAI model chosen"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")
    assert not [s for s in stand.seen if s[0] == "POST"]


def test_nothing_listening_locally_is_unavailable_not_a_retry(tmp_path):
    c = cfg_for(tmp_path, engine="ollama", base_url="http://127.0.0.1:9", tiers={"fast": "m"})
    with pytest.raises(llm.EngineUnavailable, match="Is Ollama running"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")


# ---- Ollama ----------------------------------------------------------------------------------------

def test_ollama_native_call_sets_schema_and_context(tmp_path, stand):
    stand.script = lambda p, b, h: (200, {"message": {"content": json.dumps(GOOD)}, "done_reason": "stop",
                                          "prompt_eval_count": 900, "eval_count": 40})
    c = cfg_for(tmp_path, engine="ollama", base_url=stand.url, tiers={"fast": "llama9:8b"})
    e = llm.build_engine(c)
    assert e.call("score", "p", SCHEMA, model="haiku") == GOOD
    _, path, _, body = stand.seen[-1]
    assert path == "/api/chat" and body["format"] == SCHEMA and body["stream"] is False
    assert body["options"]["num_ctx"] >= 16000
    assert [m["id"] for m in e.list_models()] == ["llama9:8b"]


# ---- Gemini ----------------------------------------------------------------------------------------

def test_gemini_call_and_model_list(tmp_path, stand):
    stand.script = lambda p, b, h: (200, {"candidates": [{"content": {"parts": [{"text": json.dumps(GOOD)}]}, "finishReason": "STOP"}],
                                          "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 30}})
    c = cfg_for(tmp_path, engine="gemini", api_key="AIza-test", base_url=stand.url, tiers={"strong": "gemini-9-pro"})
    e = llm.build_engine(c)
    assert e.call("draft", "p", SCHEMA, model="opus") == GOOD
    _, path, headers, body = stand.seen[-1]
    assert path == "/models/gemini-9-pro:generateContent" and headers["x-goog-api-key"] == "AIza-test"
    assert "AIza-test" not in path, "the key travels in a header, never in the address"
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert [m["id"] for m in e.list_models()] == ["gemini-9-pro", "gemini-9-flash"]

    stand.script = lambda p, b, h: (200, {"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(llm.EngineError, match="declined"):
        e.call("draft", "p", SCHEMA, model="opus")
    stand.script = lambda p, b, h: (400, {"error": {"message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}})
    with pytest.raises(llm.EngineUnavailable):
        e.call("draft", "p", SCHEMA, model="opus")


# ---- Claude API (the real SDK, pointed at the stand-in) ---------------------------------------------

def claude_reply(obj, stop="end_turn"):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": json.dumps(obj)}], "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 50}}


def test_claude_api_uses_structured_output_and_prices_the_call(tmp_path, stand):
    stand.script = lambda p, b, h: (200, claude_reply(GOOD))
    c = cfg_for(tmp_path, engine="anthropic", api_key="sk-ant-test", base_url=stand.url)
    out = llm.build_engine(c).call("score", "Judge this.", SCHEMA, model="haiku", effort="low")
    assert out == GOOD
    _, path, headers, body = stand.seen[-1]
    assert path.startswith("/v1/messages")
    assert "sk-ant-test" in (headers.get("x-api-key") or headers.get("authorization") or "")
    assert body["model"] == "claude-haiku-5-5" and body["system"] == llm.SYSTEM_PROMPT
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    assert body["output_config"]["effort"] == "low"
    assert "tool_choice" not in body and "thinking" not in body and "fallbacks" not in body
    row = last_call()
    assert row["cost_usd"] == pytest.approx((1000 * 0.10 + 50 * 0.50) / 1e6)


def test_claude_api_adds_refusal_fallback_on_models_that_take_it(tmp_path, stand):
    stand.script = lambda p, b, h: (200, claude_reply(GOOD))
    c = cfg_for(tmp_path, engine="anthropic", api_key="k", base_url=stand.url)
    llm.build_engine(c).call("draft", "p", SCHEMA, model="opus")
    _, path, headers, body = stand.seen[-1]
    assert body["model"] == "claude-opus-5-5" and body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in headers.get("anthropic-beta", "")


def test_claude_api_drops_a_feature_the_api_turns_down_and_remembers(tmp_path, stand):
    def script(path, body, headers):
        if "fallbacks" in body:
            return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "fallbacks: not available"}}
        return 200, claude_reply(GOOD)
    stand.script = script
    c = cfg_for(tmp_path, engine="anthropic", api_key="k", base_url=stand.url)
    e = llm.build_engine(c)
    assert e.call("draft", "p", SCHEMA, model="opus") == GOOD
    n = len(stand.seen)
    assert e.call("draft", "p", SCHEMA, model="opus") == GOOD
    assert len(stand.seen) == n + 1 and "fallbacks" not in stand.seen[-1][3]


def test_claude_api_open_schema_goes_in_the_prompt(tmp_path, stand):
    open_schema = {"type": "object", "required": ["identity"], "properties": {"identity": {"type": "object"}}}
    stand.script = lambda p, b, h: (200, claude_reply({"identity": {"name": "Pat"}}))
    c = cfg_for(tmp_path, engine="anthropic", api_key="k", base_url=stand.url)
    assert llm.build_engine(c).call("import", "p", open_schema, model="haiku") == {"identity": {"name": "Pat"}}
    body = stand.seen[-1][3]
    assert "format" not in (body.get("output_config") or {}) and "JSON Schema" in body["messages"][0]["content"]


def test_claude_api_errors(tmp_path, stand):
    c = cfg_for(tmp_path, engine="anthropic", api_key="k", base_url=stand.url)
    e = llm.build_engine(c)
    stand.script = lambda p, b, h: (200, claude_reply({}, stop="refusal"))
    with pytest.raises(llm.EngineError, match="declined"):
        e.call("score", "p", SCHEMA, model="haiku")
    stand.script = lambda p, b, h: (401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})
    with pytest.raises(llm.EngineUnavailable):
        e.call("score", "p", SCHEMA, model="haiku")
    stand.script = lambda p, b, h: (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "Your credit balance is too low"}})
    with pytest.raises(llm.LimitReached):
        e.call("score", "p", SCHEMA, model="haiku")
    assert [m["id"] for m in e.list_models()] == ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5"]


# ---- daily caps ------------------------------------------------------------------------------------

def test_daily_spending_cap_stops_api_calls(tmp_path, stand):
    stand.script = lambda p, b, h: (200, openai_reply(GOOD))
    c = cfg_for(tmp_path, engine="openai", api_key="k", base_url=stand.url + "/v1", tiers={"fast": "m"},
                prices={"m": [1000.0, 1000.0]}, daily_spend_limit_usd=1.0)
    e = llm.build_engine(c)
    e.call("score", "p", SCHEMA, model="haiku")          # costs $1.28 at these prices
    with pytest.raises(llm.LimitReached, match="spending cap"):
        e.call("score", "p", SCHEMA, model="haiku")


# ---- plan logins through other vendors' command-line tools ------------------------------------------

def fake_cli(tmp_path, name, body):
    """A stand-in command that records its arguments and stdin, then behaves as `body` says."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    script = d / f"{name}_impl.py"
    script.write_text("import sys, json, os\nargs = sys.argv[1:]\n"
                      f"open({str(tmp_path / (name + '.args'))!r}, 'w').write(json.dumps(args))\n"
                      "if '--help' in args:\n"
                      "    print('--skip-git-repo-check --sandbox --ephemeral --model --output-last-message --output-format --prompt')\n"
                      "    sys.exit(0)\n"
                      f"open({str(tmp_path / (name + '.stdin'))!r}, 'w').write(sys.stdin.read())\n"
                      f"open({str(tmp_path / (name + '.env'))!r}, 'w').write(json.dumps(dict(os.environ)))\n" + body)
    exe = d / name
    exe.write_text(f"#!/bin/sh\nexec \"{sys.executable}\" \"{script}\" \"$@\"\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


@pytest.mark.skipif(os.name == "nt", reason="stand-in commands are shell scripts")
def test_codex_cli_reads_the_final_message_file(tmp_path, monkeypatch):
    exe = fake_cli(tmp_path, "codex", "out = args[args.index('--output-last-message') + 1]\n"
                                      f"open(out, 'w').write({json.dumps(json.dumps(GOOD))})\nprint('progress noise')\n")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    c = cfg_for(tmp_path, engine="codex_cli", codex_bin=exe, tiers={"fast": "gpt-9-codex"})
    assert llm.build_engine(c).call("score", "Judge this.", SCHEMA, model="haiku") == GOOD
    args = json.loads((tmp_path / "codex.args").read_text())
    assert args[0] == "exec" and args[-1] == "-" and args[args.index("--sandbox") + 1] == "read-only"
    assert "--skip-git-repo-check" in args and "--ephemeral" in args and args[args.index("--model") + 1] == "gpt-9-codex"
    assert "Judge this." in (tmp_path / "codex.stdin").read_text()
    assert "OPENAI_API_KEY" not in json.loads((tmp_path / "codex.env").read_text()), "a stray key must not switch billing"
    assert last_call()["provider"] == "codex_cli"


@pytest.mark.skipif(os.name == "nt", reason="stand-in commands are shell scripts")
def test_codex_cli_not_signed_in_is_unavailable(tmp_path):
    exe = fake_cli(tmp_path, "codex", "sys.stderr.write('Error: Not logged in. Run codex login.')\nsys.exit(1)\n")
    c = cfg_for(tmp_path, engine="codex_cli", codex_bin=exe)
    with pytest.raises(llm.EngineUnavailable, match="not signed in"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")


@pytest.mark.skipif(os.name == "nt", reason="stand-in commands are shell scripts")
def test_gemini_cli_reads_the_json_envelope(tmp_path):
    exe = fake_cli(tmp_path, "gemini", f"print(json.dumps({{'response': {json.dumps(json.dumps(GOOD))}, 'stats': {{}}}}))\n")
    c = cfg_for(tmp_path, engine="gemini_cli", gemini_bin=exe, tiers={"fast": "flash"})
    assert llm.build_engine(c).call("score", "Judge this.", SCHEMA, model="haiku") == GOOD
    args = json.loads((tmp_path / "gemini.args").read_text())
    assert args[args.index("--output-format") + 1] == "json" and args[args.index("--model") + 1] == "flash" and "-p" in args
    assert "Judge this." in (tmp_path / "gemini.stdin").read_text()

    exe = fake_cli(tmp_path, "gemini", "print(json.dumps({'error': {'message': 'Quota exceeded for this account'}}))\nsys.exit(1)\n")
    with pytest.raises(llm.LimitReached):
        llm.build_engine(cfg_for(tmp_path, engine="gemini_cli", gemini_bin=exe)).call("score", "p", SCHEMA, model="haiku")


def test_missing_cli_explains_how_to_get_it(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "find_cli", lambda *a, **k: None)
    c = cfg_for(tmp_path, engine="codex_cli")
    with pytest.raises(llm.EngineUnavailable, match="codex login"):
        llm.build_engine(c).call("score", "p", SCHEMA, model="haiku")


# ---- trying a connection in Setup ------------------------------------------------------------------

def test_probe_lists_models_suggests_tiers_and_makes_one_call(tmp_path, stand):
    stand.script = lambda p, b, h: (200, openai_reply({"ok": True}))
    c = cfg_for(tmp_path, engine="")
    out = llm.probe(c, {"engine": "openai", "api_key": "k", "base_url": stand.url + "/v1"})
    assert out["ok"] and [m["id"] for m in out["models"]] == ["gpt-9", "gpt-9-mini"]
    assert out["tiers"] == {"fast": "gpt-9-mini", "balanced": "gpt-9-mini", "strong": "gpt-9"}
    assert c["ai"]["engine"] == "", "probing saves nothing"


def test_probe_reports_a_local_server_with_no_models(tmp_path, stand):
    c = cfg_for(tmp_path, engine="")
    out = llm.probe(c, {"engine": "lmstudio", "base_url": stand.url + "/nothing"})
    assert not out["ok"]
    out = llm.probe(c, {"engine": "ollama", "base_url": "http://127.0.0.1:9"})
    assert not out["ok"] and "Is Ollama running" in out["detail"]


def test_suggest_tiers_prefers_stable_names():
    models = [{"id": i} for i in ("gemini-9-pro", "gemini-9-pro-preview-05-06", "gemini-9-flash", "gemini-9-flash-lite", "gemini-8-pro")]
    assert llm.suggest_tiers("gemini", models) == {"fast": "gemini-9-flash-lite", "balanced": "gemini-9-flash", "strong": "gemini-9-pro"}
    assert llm.suggest_tiers("ollama", [{"id": "qwen9:14b"}]) == {"fast": "qwen9:14b", "balanced": "qwen9:14b", "strong": "qwen9:14b"}


# ---- only models that run are offered ------------------------------------------------------------

def test_probe_offers_only_models_that_answer(tmp_path, stand):
    """A provider's list can include a model this key cannot use (retired for new accounts). Test
    connection tries each likely one and leaves out those that will not run."""
    def script(path, body, headers):
        if "gemini-9-pro" in path:
            return 404, {"error": {"code": 404, "message": "This model models/gemini-9-pro is no longer available to new users.",
                                   "status": "NOT_FOUND"}}
        return 200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"ok": True})}]}, "finishReason": "STOP"}],
                     "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2}}
    stand.script = script
    c = cfg_for(tmp_path, engine="")
    out = llm.probe(c, {"engine": "gemini", "api_key": "AIza-test", "base_url": stand.url})
    assert out["ok"], out
    assert [m["id"] for m in out["models"]] == ["gemini-9-flash"]
    assert [d["id"] for d in out["dropped"]] == ["gemini-9-pro"] and "will not run" in out["dropped"][0]["why"]
    assert set(out["recommended"].values()) == {"gemini-9-flash"} and set(out["tiers"].values()) == {"gemini-9-flash"}
    assert out["why"]["strong"]


def test_zero_quota_is_unavailable_not_a_pause():
    e = llm._http_error("Gemini", 429, '{"error": {"message": "Quota exceeded for metric: generate_content_free_tier_requests, limit: 0, model: gemini-9-pro"}}', "gemini-9-pro")
    assert isinstance(e, llm.EngineUnavailable) and "not included" in str(e)
    assert isinstance(llm._http_error("Gemini", 429, "Resource has been exhausted, limit: 15", "m"), llm.LimitReached)


def test_shortlist_keeps_the_newest_of_each_family():
    ids = ["gemini-1.5-pro", "gemini-2.5-pro", "gemini-3-pro-preview", "gemini-3-flash", "gemini-2.5-flash",
           "gemini-2.0-flash-001", "gemini-2.5-flash-lite"]
    short = llm.shortlist("gemini", [{"id": i} for i in ids])
    assert "gemini-1.5-pro" not in short and {"gemini-2.5-pro", "gemini-3-pro-preview", "gemini-3-flash", "gemini-2.5-flash-lite"} <= set(short)


def test_local_recommendation_puts_the_biggest_model_on_writing():
    models = [{"id": "a:3b", "name": "a:3b (3B)"}, {"id": "b:32b", "name": "b:32b (32B)"}, {"id": "c:14b", "name": "c:14b (14B)"}]
    assert llm.recommend("ollama", models) == {"fast": "a:3b", "balanced": "c:14b", "strong": "b:32b"}


# ---- prices from the public list ------------------------------------------------------------------

def test_public_price_list_is_parsed_checked_and_used(tmp_path):
    from headstart import prices
    c = cfg_for(tmp_path, engine="gemini")
    sample = {f"filler-{i}": {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6} for i in range(60)}
    sample.update({"gemini/gemini-9-flash": {"input_cost_per_token": 3e-7, "output_cost_per_token": 2.5e-6},
                   "silly": {"input_cost_per_token": 5, "output_cost_per_token": 5},
                   "sample_spec": {"note": "not a model"}})
    assert prices.refresh(c, force=True, fetch=lambda: json.dumps(sample).encode()) > 50
    assert llm.price(c, "gemini-9-flash") == (0.3, 2.5), "the bare name finds the provider-prefixed entry"
    assert llm.price(c, "silly") is None, "absurd prices are dropped"
    c["ai"]["prices"] = {"gemini-9-flash": [1, 1]}
    assert llm.price(c, "gemini-9-flash") == (1.0, 1.0), "the person's own price wins"
    # a broken download keeps the saved copy
    assert prices.refresh(c, force=True, fetch=lambda: b"{}") == 0 and prices.lookup(c, "gemini-9-flash") == (0.3, 2.5)
    assert prices.refresh(c, force=True, fetch=lambda: b"<html>not json") == 0
