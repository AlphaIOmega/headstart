"""Proof that no draft reaches prefill without passing the verify step.

Three parts:
  1. Structure (read from the source with ast): one caller of the filler, one place that approves, and a
     closed list of functions that may write packet text. A new writer or caller fails here until reviewed.
  2. Every state: the pipeline is stepped one task at a time and approve + prefill are tried at each step,
     then every way a packet can be "not verified" is built by hand and tried against the routes AND the
     filler itself (which must refuse before a browser is ever launched).
  3. Form answers, which are model-written text outside the packet.
"""
import ast
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from headstart import db, pipeline, tailor, truth
from headstart.apply import filler
from headstart.llm import EngineError, MockEngine
from headstart.util import now_iso
from headstart.web.app import make_app
from headstart.worker import Worker

SRC = Path(filler.__file__).resolve().parents[1]
DESC = "Run technical discovery and demos. Remote anywhere in the United States."


class Launched(Exception):
    """Raised by the fake Playwright: the filler got past its gate and tried to open a browser."""


@pytest.fixture()
def no_browser(monkeypatch):
    import playwright.sync_api
    from headstart import render

    def launch():
        raise Launched()
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", launch)
    monkeypatch.setattr(render, "ensure_rendered", lambda packet_id, cfg: {})


def fills(job_id, cfg) -> bool:
    """True when the filler would open the browser for this job."""
    try:
        filler.prefill_job(job_id, cfg)
    except Launched:
        return True
    return False


def routes_refuse(cfg, job_id) -> bool:
    c = TestClient(make_app(cfg), follow_redirects=False)
    return c.post(f"/job/{job_id}/approve").status_code == 409 and c.post(f"/job/{job_id}/prefill").status_code == 409


def new_job(cfg):
    return pipeline.add_manual(cfg, "https://example.com/apply", "Acme", "Solutions Engineer", "Remote - US", DESC)


def approved_job(cfg, engine=None):
    job_id = new_job(cfg)
    Worker(cfg, engine=engine or MockEngine(cfg)).drain()
    assert truth.gate(db.latest_packet(job_id)) == []
    db.set_status(job_id, "approved", approved_at=now_iso())
    return job_id


# ---- 1. structure --------------------------------------------------------------------------------

def _functions(tree):
    """Yield (function name, node) for every call site, with the innermost enclosing function."""
    def walk(node, fn):
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if isinstance(child, ast.Call):
                yield name, child
            yield from walk(child, name)
    yield from walk(tree, "<module>")


def _sources():
    for p in sorted(SRC.rglob("*.py")):
        yield p.relative_to(SRC).as_posix(), ast.parse(p.read_text(encoding="utf-8"))


def _called(call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def test_the_filler_has_exactly_one_caller_and_it_is_the_gated_route():
    callers = {(mod, fn) for mod, tree in _sources() for fn, call in _functions(tree) if _called(call) == "prefill_job"}
    assert callers == {("web/app.py", "run")}             # the thread body inside the /prefill route
    typers = {(mod, fn) for mod, tree in _sources() for fn, call in _functions(tree) if _called(call) == "fill_page"}
    assert typers == {("apply/filler.py", "prefill_job")}


def test_only_the_approve_route_approves_and_only_the_filler_marks_filled():
    setters = {}
    for mod, tree in _sources():
        for fn, call in _functions(tree):
            if _called(call) == "set_status" and len(call.args) > 1 and isinstance(call.args[1], ast.Constant):
                setters.setdefault(call.args[1].value, set()).add((mod, fn))
            if _called(call) in ("update", "insert") and call.args and getattr(call.args[0], "value", "") == "jobs":
                for d in [a for a in call.args if isinstance(a, ast.Dict)]:
                    for k, v in zip(d.keys, d.values):
                        if getattr(k, "value", "") == "status" and isinstance(v, ast.Constant):
                            setters.setdefault(v.value, set()).add((mod, fn))
    assert setters["approved"] == {("web/app.py", "approve")}
    assert setters["filled"] == {("apply/filler.py", "prefill_job")}
    raw = [m for p in SRC.rglob("*.py") for m in re.findall(r"SET\s+status\s*=\s*'(approved|filled)'", p.read_text())]
    assert raw == []


def test_packet_text_has_a_closed_list_of_writers():
    """Whatever a form or file can carry lives in packets.resume / letter / answers, and packets.truth says
    whether it passed. These are the only functions allowed to write them."""
    content = {"resume", "letter", "answers", "truth"}
    writers = {}
    for mod, tree in _sources():
        for fn, call in _functions(tree):
            if _called(call) in ("update", "insert") and call.args and getattr(call.args[0], "value", "") == "packets":
                dicts = [a for a in call.args if isinstance(a, ast.Dict)]
                assert dicts, f"{mod}:{fn} writes packets from a dict the test cannot read; write a literal"
                keys = {getattr(k, "value", "?") for d in dicts for k in d.keys}
                if keys & content or "?" in keys:
                    writers.setdefault((mod, fn), set()).update(keys & content | ({"?"} & keys))
    assert writers == {
        ("tailor.py", "draft_packet"): {"resume", "letter"},      # a new version, born with no truth at all
        ("web/app.py", "edit"): {"resume", "letter"},             # the owner's own words, stamped by truth.resolve
        ("truth.py", "check_packet"): {"truth"},                  # the verify step
        ("truth.py", "resolve"): {"truth"},                       # the owner edits or confirms a line
        ("pipeline.py", "finish_packet"): {"truth"},              # adds layout / ATS warnings only
        ("tailor.py", "draft_answers"): {"answers"},              # rule-checked below
    }
    raw = [p.name for p in SRC.rglob("*.py") if re.search(r"(UPDATE|INSERT INTO)\s+packets", p.read_text())]
    assert raw == []


def test_approve_prefill_and_the_filler_all_ask_the_one_gate():
    askers = {(mod, fn) for mod, tree in _sources() for fn, call in _functions(tree) if _called(call) == "gate"}
    assert {("web/app.py", "approve"), ("web/app.py", "prefill"), ("apply/filler.py", "prefill_job")} <= askers


# ---- 2. every state ------------------------------------------------------------------------------

def test_no_step_of_the_pipeline_can_be_approved_or_filled_before_verify_has_run(cfg, no_browser):
    job_id = new_job(cfg)
    worker = Worker(cfg, engine=MockEngine(cfg))
    done, saw_unverified_packet = [], False
    while True:
        task = db.q1("SELECT kind FROM tasks WHERE status='queued' ORDER BY priority DESC, id ASC LIMIT 1")
        packet = db.latest_packet(job_id)
        if "verify" not in done:
            saw_unverified_packet |= packet is not None
            if packet:
                assert truth.gate(packet) == ["the fact check has not run on this version"]
                assert routes_refuse(cfg, job_id)
            db.update("jobs", job_id, {"status": "approved"})          # even if something approved it early
            assert not fills(job_id, cfg)
            db.update("jobs", job_id, {"status": "new"})
        if not task:
            break
        assert worker.run_one()
        done.append(task["kind"])
    assert saw_unverified_packet and done.index("draft") < done.index("verify") < done.index("render")
    assert db.job(job_id)["status"] == "ready" and truth.gate(db.latest_packet(job_id)) == []
    assert not fills(job_id, cfg)                                       # verified, but not approved
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.post(f"/job/{job_id}/prefill").status_code == 409
    assert c.post(f"/job/{job_id}/approve").status_code == 303
    assert fills(job_id, cfg)                                           # the one way through


def test_a_regenerated_version_is_locked_until_it_is_checked_even_though_the_job_was_approved(cfg, no_browser):
    job_id = approved_job(cfg)
    assert fills(job_id, cfg)
    worker = Worker(cfg, engine=MockEngine(cfg))
    pipeline.request_draft(job_id, notes="Shorter.")
    assert worker.run_one(kinds=("draft",))                             # version 2 exists, unverified
    assert db.latest_packet(job_id)["version"] == 2 and db.job(job_id)["status"] == "approved"
    assert not fills(job_id, cfg) and routes_refuse(cfg, job_id)
    assert db.events(job_id)[-1]["kind"] == "prefill_refused"
    worker.drain()
    assert fills(job_id, cfg)


def test_a_verify_task_that_crashes_leaves_the_packet_locked(cfg, no_browser, monkeypatch):
    job_id = new_job(cfg)
    monkeypatch.setattr(truth, "check_packet", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    Worker(cfg, engine=MockEngine(cfg)).drain()
    assert db.latest_packet(job_id)["truth"] is None and db.job(job_id)["stage"] == "error"
    db.update("jobs", job_id, {"status": "approved"})
    assert not fills(job_id, cfg) and routes_refuse(cfg, job_id)


def test_when_the_model_check_cannot_run_the_packet_waits_for_zane(cfg, no_browser):
    def broken(prompt):
        raise EngineError("timed out after 420s")
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg, responses={"verify": broken})).drain()
    for t in db.q("SELECT id FROM tasks WHERE kind='verify' AND status='queued'"):     # skip the retry waits
        db.x("UPDATE tasks SET not_before=NULL WHERE id=?", (t["id"],))
    for _ in range(6):
        db.x("UPDATE tasks SET not_before=NULL WHERE status='queued'")
        Worker(cfg, engine=MockEngine(cfg, responses={"verify": broken})).drain()
    p = db.latest_packet(job_id)
    assert db.job(job_id)["status"] == "ready" and p["truth"]["model_checked"] is False
    assert [f["key"] for f in truth.blocking(p["truth"])] == [truth.FACTCHECK_KEY]
    db.update("jobs", job_id, {"status": "approved"})
    assert not fills(job_id, cfg) and routes_refuse(cfg, job_id)
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert "I have read every line myself" in c.get(f"/job/{job_id}").text
    assert c.post(f"/job/{job_id}/confirm", data={"key": truth.FACTCHECK_KEY}).json()["blocking"] == 0
    assert fills(job_id, cfg)                                           # only after his explicit say-so


def test_recheck_runs_the_model_layer_again_and_keeps_his_own_edits(cfg, no_browser):
    job_id = new_job(cfg)
    cfg["ai"]["verify_with_llm"] = True
    worker = Worker(cfg, engine=MockEngine(cfg))
    worker.drain()
    p = db.latest_packet(job_id)
    truth.check_packet(p["id"], None, cfg)                              # as if the model layer had failed
    assert truth.gate(db.packet(p["id"])) == ["1 flagged line to settle"]
    c = TestClient(make_app(cfg), follow_redirects=False)
    c.post(f"/job/{job_id}/edit", data={"key": "summary", "text": "My own summary of 12 years."})
    assert c.post(f"/job/{job_id}/recheck").status_code == 303
    worker.drain()
    t = db.latest_packet(job_id)["truth"]
    assert t["model_checked"] is True and truth.gate(db.latest_packet(job_id)) == []
    assert t["user"]["summary"]["how"] == "edited"                      # "12 years" stays his statement


def test_a_line_the_model_did_not_grade_is_blocked(cfg, no_browser):
    only_some = lambda prompt: {"items": [{"key": k, "verdict": "supported", "note": ""}
                                          for k in re.findall(r"^key: (\S+)$", prompt, re.M)[1:]]}
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg, responses={"verify": only_some})).drain()
    flags = truth.blocking(db.latest_packet(job_id)["truth"])
    assert len(flags) == 1 and flags[0]["kind"] == "unchecked"
    db.update("jobs", job_id, {"status": "approved"})
    assert not fills(job_id, cfg) and routes_refuse(cfg, job_id)


@pytest.mark.parametrize("verdict", ["unsupported", "nonsense", None])
def test_anything_but_supported_or_stretch_blocks(cfg, no_browser, verdict):
    grade = lambda prompt: {"items": [{"key": k, "verdict": verdict if k == "summary" else "supported", "note": ""}
                                      for k in re.findall(r"^key: (\S+)$", prompt, re.M)]}
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg, responses={"verify": grade})).drain()
    db.update("jobs", job_id, {"status": "approved"})
    assert not fills(job_id, cfg) and routes_refuse(cfg, job_id)


@pytest.mark.parametrize("change", ["summary", "bullet", "letter", "headline", "skills", "new bullet"])
def test_text_that_changes_after_the_check_by_any_route_but_his_own_edit_locks_the_packet(cfg, no_browser, change):
    job_id = approved_job(cfg)
    p = db.latest_packet(job_id)
    resume, letter = p["resume"], p["letter"]
    if change == "summary":
        resume["summary"]["text"] += " Exceeded quota by 140%."
    elif change == "bullet":
        resume["experiences"][0]["bullets"][0]["text"] = "Closed $4M as a Solutions Engineer."
    elif change == "letter":
        letter["paragraphs"][0]["text"] += " I have ten years of pre-sales experience."
    elif change == "headline":
        resume["headline"] = "Senior Solutions Engineer"
    elif change == "skills":
        resume["competencies"] = list(resume.get("competencies") or []) + ["Salesforce"]
    else:
        resume["experiences"][0]["bullets"].append({"text": "Invented line.", "source_ids": []})
    db.x("UPDATE packets SET resume=?, letter=? WHERE id=?", (db.dumps(resume), db.dumps(letter), p["id"]))
    assert "changed after the fact check" in truth.gate(db.packet(p["id"]))[0]
    assert not fills(job_id, cfg) and routes_refuse(cfg, job_id)


def test_his_own_edit_and_his_own_confirmation_are_the_only_things_that_unlock(cfg, no_browser):
    grade = lambda prompt: {"items": [{"key": k, "verdict": "unsupported" if k in ("summary", "letter:0") else "supported",
                                       "note": "x"} for k in re.findall(r"^key: (\S+)$", prompt, re.M)]}
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg, responses={"verify": grade})).drain()
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert routes_refuse(cfg, job_id)
    c.post(f"/job/{job_id}/edit", data={"key": "summary", "text": "Words I typed myself."})
    assert routes_refuse(cfg, job_id)                                   # one flag still open
    c.post(f"/job/{job_id}/confirm", data={"key": "letter:0"})
    assert truth.gate(db.latest_packet(job_id)) == []
    assert c.post(f"/job/{job_id}/approve").status_code == 303 and fills(job_id, cfg)
    c.post(f"/job/{job_id}/edit", data={"key": "letter:1", "text": "An unflagged line, reworded by me."})
    assert truth.gate(db.latest_packet(job_id)) == [] and fills(job_id, cfg)      # an edit never strands a packet


def test_the_prefill_route_starts_the_filler_only_for_an_approved_verified_packet(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(filler, "prefill_job", lambda job_id, cfg: started.append(job_id))
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.post(f"/job/{job_id}/prefill").status_code == 409 and not started
    assert c.post(f"/job/{job_id}/approve").status_code == 303
    assert c.post(f"/job/{job_id}/prefill").status_code == 200
    for _ in range(100):
        if started:
            break
        time.sleep(0.02)
    assert started == [job_id]


def test_old_packets_without_fingerprints_do_not_pass(cfg, no_browser):
    job_id = approved_job(cfg)
    p = db.latest_packet(job_id)
    db.update("packets", p["id"], {"truth": {"flags": [], "verdicts": {}, "checked_at": now_iso()}})
    assert truth.gate(db.packet(p["id"])) == ["the fact check has not run on this version"]
    assert not fills(job_id, cfg)


# ---- 3. form answers -----------------------------------------------------------------------------

def _answers(cfg, text, source_ids=()):
    job_id = approved_job(cfg)
    db.update("jobs", job_id, {"questions": [{"id": "q1", "label": "Why do you want this role?", "type": "textarea"}]})
    engine = MockEngine(cfg, responses={"answer": {"answers": [
        {"id": "q1", "answer": text, "source_ids": list(source_ids), "needs_user": False, "note": ""}]}})
    tailor.draft_answers(job_id, engine, cfg)
    packet = db.latest_packet(job_id)
    return packet["answers"]["q1"], filler.build_data(db.job(job_id), packet, cfg)["answers"]


def test_a_clean_model_answer_is_typed(cfg):
    a, typed = _answers(cfg, "I run requirements interviews with clinics for platforms serving 12,000+ staff.",
                        ["hosp-discovery"])
    assert a["checked"] and a["flags"] == [] and "q1" in typed


@pytest.mark.parametrize("text,ids", [
    ("I exceeded quota every quarter.", ["hosp-discovery"]),                       # never-claim phrase
    ("I ran discovery for 90,000 users.", ["hosp-discovery"]),                     # a number the bank lacks
    ("As a Solutions Engineer I led discovery.", ["hosp-discovery"]),              # a title never held
    ("I lead technical discovery.", ["made-up-id"]),                              # cites nothing real
])
def test_a_model_answer_that_breaks_a_truth_rule_is_never_typed(cfg, text, ids):
    a, typed = _answers(cfg, text, ids)
    assert a["flags"] and a["needs_user"] and typed == {}


def test_answers_drafted_before_the_check_existed_are_not_typed(cfg):
    job_id = approved_job(cfg)
    p = db.latest_packet(job_id)
    db.update("packets", p["id"], {"answers": {"q1": {"label": "Why?", "answer": "Because.", "needs_user": False}}})
    assert filler.build_data(db.job(job_id), db.packet(p["id"]), cfg)["answers"] == {}
