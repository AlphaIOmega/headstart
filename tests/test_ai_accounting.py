"""F: transport-level AI accounting. A logical call and its transport attempts are logged apart; a spending cap is
a hard limit only where the price and the most a request can produce are known (atomic holds), and a soft limit
otherwise; Headstart's own caps say when they reset and queued work resumes then; provider limits back off."""
import json
import threading

import pytest

from headstart import db, llm, pipeline
from headstart.config import make_config
from headstart.llm import Engine, LimitReached
from headstart.util import iso_in
from headstart.worker import Worker

SCHEMA = {"type": "object", "properties": {"score": {"type": "integer", "maximum": 100}, "one_line": {"type": "string"}},
          "required": ["score", "one_line"]}
GOOD = {"score": 70, "one_line": "fits"}


class Fake(Engine):
    """An API engine with no network: answers come from a list; a gate can hold a call open."""
    name = "fake"
    kind = "api"
    max_output = 1000

    def __init__(self, cfg, answers=None, gate=None, raise_=None):
        super().__init__(cfg)
        self.answers, self.gate, self.raise_ = list(answers or [GOOD]), gate, raise_
        self.entered = threading.Event()

    def _complete(self, prompt, schema, model, effort, tokens):
        self.entered.set()
        if self.gate:
            self.gate.wait(5)
        if self.raise_:
            raise self.raise_
        tokens[0] += 1000
        tokens[1] += 100
        return json.dumps(self.answers.pop(0) if len(self.answers) > 1 else self.answers[0])


def cfg_for(tmp_path, **ai):
    c = make_config({"ai": {"engine": "mock", "timeout_seconds": 30, **ai}, "paths": {"data": str(tmp_path / "data")}})
    db.init(c.db_path)
    return c


def test_a_repair_is_a_second_transport_attempt_of_one_logical_call(tmp_path):
    c = cfg_for(tmp_path)
    Fake(c, answers=[{"score": "high"}, GOOD]).call("score", "p", SCHEMA, model="m")
    call = db.q1("SELECT * FROM llm_calls")
    assert (call["attempts"], call["repairs"], call["ok"], call["tokens_in"]) == (2, 1, 1, 2000)
    tries = db.q("SELECT kind, ok, failure, tokens_in FROM llm_attempts WHERE call_id=? ORDER BY n", (call["id"],))
    assert tries == [{"kind": "first", "ok": 0, "failure": "shape", "tokens_in": 1000},
                     {"kind": "repair", "ok": 1, "failure": None, "tokens_in": 1000}]


def test_concurrent_calls_cannot_both_pass_a_small_cap(tmp_path):
    c = cfg_for(tmp_path, prices={"m": [1.0, 5.0]})
    one = Fake(c).worst_case("p", "m")
    c["ai"]["daily_spend_limit_usd"] = one * 1.5                            # room for one call in progress, not two
    gate = threading.Event()
    a = Fake(c, gate=gate)
    assert a.limit_kind("m") == "hard"
    t = threading.Thread(target=lambda: a.call("score", "p", SCHEMA, model="m"))
    t.start()
    assert a.entered.wait(5)
    assert db.scalar("SELECT COUNT(*) FROM ai_reservations") == 1
    with pytest.raises(LimitReached, match="held for calls in progress") as e:
        Fake(c).call("score", "p", SCHEMA, model="m")
    assert e.value.resets_at == llm.reset_at()
    gate.set()
    t.join(5)
    assert db.scalar("SELECT COUNT(*) FROM ai_reservations") == 0          # released; only the real cost counts
    assert db.q1("SELECT reserved_usd FROM llm_calls")["reserved_usd"] == pytest.approx(one)
    Fake(c).call("score", "p", SCHEMA, model="m")                          # the actual cost was small


def test_an_expired_hold_from_a_crashed_call_does_not_block(tmp_path):
    c = cfg_for(tmp_path, prices={"m": [1.0, 5.0]}, daily_spend_limit_usd=1.0)
    db.insert("ai_reservations", {"purpose": "draft", "amount_usd": 50.0, "created_at": iso_in(hours=-2),
                                  "expires_at": iso_in(minutes=-90)})
    assert Fake(c).call("score", "p", SCHEMA, model="m") == GOOD
    assert db.scalar("SELECT COUNT(*) FROM ai_reservations") == 0          # cleaned up on the next hold


def test_unknown_pricing_is_a_soft_limit_and_says_so(tmp_path):
    c = cfg_for(tmp_path, daily_spend_limit_usd=0.01)
    e = Fake(c)
    assert e.limit_kind("unpriced-model") == "soft"
    e.call("score", "p", SCHEMA, model="unpriced-model")
    row = db.q1("SELECT priced, cost_usd, reserved_usd FROM llm_calls")
    assert row == {"priced": 0, "cost_usd": None, "reserved_usd": None}
    assert db.scalar("SELECT COUNT(*) FROM ai_reservations") == 0
    c["ai"]["daily_spend_limit_usd"] = 0
    assert e.limit_kind("m") == ""


def test_headstarts_own_cap_resets_at_midnight_and_the_queue_waits_until_then(tmp_path, monkeypatch):
    c = cfg_for(tmp_path, daily_call_limit=1)
    Fake(c).call("score", "p", SCHEMA, model="m")
    with pytest.raises(LimitReached) as e:
        Fake(c).call("score", "p", SCHEMA, model="m")
    assert e.value.resets_at == llm.reset_at() and "starts again on its own at midnight" in str(e.value)
    monkeypatch.setattr(pipeline.notify, "system_alert", lambda *a, **k: None)
    pipeline.add_manual(c, "https://example.com/1", "Acme", "Solutions Engineer", "Remote", "Run discovery.")
    Worker(c, engine=Fake(c)).drain()
    assert db.kv_get("engine_down")["until"] == llm.reset_at()


def test_a_providers_temporary_limit_backs_off_and_is_classified(tmp_path, monkeypatch):
    c = cfg_for(tmp_path)
    with pytest.raises(LimitReached) as e:
        Fake(c, raise_=LimitReached("Claude API rate limit: slow down")).call("score", "p", SCHEMA, model="m")
    assert e.value.resets_at is None
    assert db.q1("SELECT failure FROM llm_calls")["failure"] == "limit"
    assert db.q1("SELECT failure FROM llm_attempts")["failure"] == "limit"
    monkeypatch.setattr(pipeline.notify, "system_alert", lambda *a, **k: None)
    pipeline.add_manual(c, "https://example.com/2", "Acme", "Solutions Engineer", "Remote", "Run discovery.")
    before = iso_in(minutes=29)
    Worker(c, engine=Fake(c, raise_=LimitReached("quota"))).drain()
    assert before < db.kv_get("engine_down")["until"] <= iso_in(minutes=31)


def test_failures_are_stored_without_keys(tmp_path):
    c = cfg_for(tmp_path)
    with pytest.raises(llm.EngineError):
        Fake(c, raise_=llm.EngineError("bad request with api_key=sk-live-abcdefghijkl and Bearer abcdefghijklmnop")).call(
            "score", "p", SCHEMA, model="m")
    err = db.q1("SELECT error, failure FROM llm_calls")
    assert "sk-live" not in err["error"] and "abcdefghijklmnop" not in err["error"] and err["failure"] == "error"


def test_a_claude_code_without_json_output_is_unavailable(tmp_path, monkeypatch):
    c = cfg_for(tmp_path, engine="claude_code")
    monkeypatch.setattr(llm, "_flags", lambda *a: {"--model", "--help"})
    monkeypatch.setattr(llm.ClaudeCodeEngine, "binary", property(lambda self: "/usr/bin/true"))
    with pytest.raises(llm.EngineUnavailable, match="too old"):
        llm.ClaudeCodeEngine(c).call("score", "p", SCHEMA)
