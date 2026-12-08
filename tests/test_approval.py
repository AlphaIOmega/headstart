"""Approval of one exact packet revision (A1).

What is proven here, beyond tests/test_verify_gate.py:
  - anything that changes what would be sent, after approval, needs a fresh approval (contact details, the
    application link, a cited career-bank entry, a new form answer), and the page says what changed
  - stale UI actions (an older version, a line changed elsewhere) are refused with the latest version named
  - a fact check or file build that finishes late for an older version publishes nothing for the newer one
  - concurrent answer drafts do not overwrite each other
  - a v0.4.0 database upgrades in place, idempotently, keeping history, and asks for a fresh approval
  - the filler checks again right before typing, so a change made while the browser opens is never typed
"""
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from headstart import approval, db, notify, pipeline, render, tailor, truth
from headstart.apply import filler
from headstart.llm import MockEngine
from headstart.util import now_iso
from headstart.web.app import make_app
from headstart.worker import Worker

from helpers import approve, approve_form, latest_id, page_approval_form

DESC = "Run technical discovery and demos. Remote anywhere in the United States."
FIXTURES = Path(__file__).parent / "fixtures"


def new_job(cfg, url="https://boards.greenhouse.io/acme/jobs/1"):
    return pipeline.add_manual(cfg, url, "Acme", "Solutions Engineer", "Remote - US", DESC)


@pytest.fixture()
def approved(cfg):
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert approve(c, cfg, job_id).status_code == 303
    assert approval.authorize(job_id, cfg)["ok"]
    return job_id


def edit_profile(cfg, change):
    path = cfg.path("profile")
    prof = yaml.safe_load(path.read_text())
    change(prof)
    path.write_text(yaml.safe_dump(prof, sort_keys=False))


def state(cfg, job_id):
    return approval.state(db.job(job_id), db.latest_packet(job_id), cfg)


# ---- what an approval covers ---------------------------------------------------------------------

def test_the_record_holds_the_exact_approved_text_and_no_contact_details(cfg, approved):
    rec = approval.latest_record(approved)
    p = db.latest_packet(approved)
    assert rec["packet_id"] == p["id"] and rec["version"] == 1 and len(rec["revision"]) == 64
    assert rec["payload"]["resume"] == p["resume"] and rec["payload"]["letter"] == p["letter"]
    assert rec["destination"] == filler.apply_url(db.job(approved))
    raw = db.scalar("SELECT payload FROM approvals WHERE id=?", (rec["id"],))
    assert "pat@example.com" not in raw and "010-0100" not in raw            # digests only for typed details
    assert state(cfg, approved)["kind"] == "current"


@pytest.mark.parametrize("change,section", [
    (lambda cfg, j: edit_profile(cfg, lambda p: p["identity"].update(phone="(555) 010-9999")), "fields"),
    (lambda cfg, j: db.update("jobs", j, {"apply_url": "https://jobs.lever.co/other/2"}), "destination"),
    (lambda cfg, j: edit_profile(cfg, lambda p: p["experiences"][0].update(title="Senior Clinical Systems Analyst")),
     "resume"),
    (lambda cfg, j: cfg["apply"].update(upload_format="docx"), "upload"),
])
def test_a_change_after_approval_needs_a_fresh_approval(cfg, approved, change, section):
    change(cfg, approved)
    st = state(cfg, approved)
    assert st["kind"] == "stale" and section in st["changed"] and "packet" not in st["changed"]
    auth = approval.authorize(approved, cfg)
    assert not auth["ok"] and "changed after you approved it" in auth["reasons"][0]
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.post(f"/job/{approved}/prefill", data={"packet_id": latest_id(approved)}).status_code == 409
    assert approval.SECTION_TEXT[section] in c.get(f"/job/{approved}").text
    assert approve(c, cfg, approved).status_code == 303 and approval.authorize(approved, cfg)["ok"]


def test_a_cited_bank_entry_that_changes_reopens_the_approval_and_the_confirmation(cfg):
    grade = lambda prompt: {"items": [{"key": k, "verdict": "unsupported" if k == "summary" else "supported",
                                       "note": "x"} for k in __import__("re").findall(r"^key: (\S+)$", prompt, __import__("re").M)]}
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg, responses={"verify": grade})).drain()
    p = db.latest_packet(job_id)
    cited = (p["resume"].get("summary") or {}).get("source_ids") or []
    assert cited, "the mock summary cites the bank"
    c = TestClient(make_app(cfg), follow_redirects=False)
    r = c.post(f"/job/{job_id}/confirm", data={"key": "summary", "packet_id": str(p["id"])})
    assert r.json()["gate"] == []
    rec = db.latest_packet(job_id)["truth"]["user"]["summary"]
    assert rec["how"] == "confirmed" and rec["version"] == 1 and rec["e"] and rec["settled"] == ["unsupported"]
    assert approve(c, cfg, job_id).status_code == 303

    def reword(prof):
        for coll in ("positioning",):
            for e in prof.get(coll) or []:
                if e["id"] in cited:
                    e["text"] += " Also on call weekends."
        for e in prof["experiences"]:
            for b in e["bullets"]:
                if b["id"] in cited:
                    b["text"] += " Also on call weekends."
    edit_profile(cfg, reword)
    assert "sources" in state(cfg, job_id)["changed"]
    truth.check_packet(p["id"], MockEngine(cfg, responses={"verify": grade}), cfg)
    # His confirmation was for the line as backed by the old wording: it no longer settles the flag.
    assert [f["key"] for f in truth.blocking(db.packet(p["id"])["truth"])] == ["summary"]


def test_a_new_typed_answer_after_approval_needs_a_fresh_approval(cfg, approved):
    engine = MockEngine(cfg, responses={"answer": {"answers": [
        {"id": "asked-new", "answer": "I run requirements interviews with clinics.", "source_ids": ["hosp-discovery"],
         "needs_user": False, "note": ""}]}})
    tailor.draft_answers(approved, engine, cfg, extra_question="Why this role?")
    st = state(cfg, approved)
    assert st["kind"] == "stale" and st["changed"] == ["answers"]


def test_a_flagged_answer_is_not_typed_so_it_does_not_reopen_the_approval(cfg, approved):
    engine = MockEngine(cfg, responses={"answer": {"answers": [
        {"id": "asked-new", "answer": "I exceeded quota every quarter.", "source_ids": ["hosp-discovery"],
         "needs_user": False, "note": ""}]}})
    tailor.draft_answers(approved, engine, cfg, extra_question="Biggest win?")
    assert state(cfg, approved)["kind"] == "current"


# ---- stale actions from the page ------------------------------------------------------------------

def test_an_edit_from_an_older_page_is_refused_and_names_the_latest_version(cfg, approved):
    old = latest_id(approved)
    worker = Worker(cfg, engine=MockEngine(cfg))
    pipeline.request_draft(approved, notes="Shorter.")
    worker.drain()
    c = TestClient(make_app(cfg), follow_redirects=False)
    before = db.latest_packet(approved)["resume"]["headline"]
    r = c.post(f"/job/{approved}/edit", data={"key": "headline", "text": "Typed into an old tab", "packet_id": old})
    assert r.status_code == 409 and r.json()["conflict"] and r.json()["latest_version"] == 2
    assert r.json()["latest_url"].endswith("?v=2#job")
    assert db.latest_packet(approved)["resume"]["headline"] == before
    r = c.post(f"/job/{approved}/confirm", data={"key": "headline", "packet_id": old})
    assert r.status_code == 409
    r = c.post(f"/job/{approved}/edit", data={"key": "headline", "text": "No packet id"})
    assert r.status_code == 409


def test_an_edit_to_a_line_changed_in_another_window_is_refused(cfg, approved):
    c = TestClient(make_app(cfg), follow_redirects=False)
    pid = latest_id(approved)
    base = truth.line_hash(db.latest_packet(approved), "headline")
    assert c.post(f"/job/{approved}/edit", data={"key": "headline", "text": "First window", "packet_id": pid,
                                                 "base": base}).status_code == 200
    r = c.post(f"/job/{approved}/edit", data={"key": "headline", "text": "Second window", "packet_id": pid, "base": base})
    assert r.status_code == 409 and db.latest_packet(approved)["resume"]["headline"] == "First window"


def test_a_form_approval_of_an_older_page_shows_the_job_page_with_the_reason(cfg):
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    c = TestClient(make_app(cfg), follow_redirects=False)
    form = page_approval_form(c, job_id)
    c.post(f"/job/{job_id}/edit", data={"key": "headline", "text": "Changed after the page loaded",
                                         "packet_id": form["packet_id"]})
    r = c.post(f"/job/{job_id}/approve", data=form)
    assert r.status_code == 409 and "Nothing was approved" in r.text and 'role="alert"' in r.text
    assert approval.latest_record(job_id) is None and db.job(job_id)["status"] == "ready"
    assert "Approve version 1" in r.text


def test_verification_and_approval_carry_different_labels(cfg):
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    c = TestClient(make_app(cfg), follow_redirects=False)
    page = c.get(f"/job/{job_id}").text
    assert "Fact check, version 1: passed" in page and "Your approval: not given yet" in page
    approve(c, cfg, job_id)
    page = c.get(f"/job/{job_id}").text
    assert "Your approval: version 1 approved" in page and "Approve version 1" not in page
    kit = c.get(f"/job/{job_id}/apply").text
    assert "Version 1, approved" in kit and "/file/resume_docx?v=1" in kit


# ---- background work keeps its packet --------------------------------------------------------------

def test_a_late_check_for_version_1_does_not_publish_or_announce_version_2(cfg, monkeypatch):
    announced = []
    monkeypatch.setattr(notify, "packet_ready", lambda job, cfg, blocking=0, packet_id=None: announced.append(job["id"]))
    job_id = new_job(cfg)
    worker = Worker(cfg, engine=MockEngine(cfg))
    while worker.run_one(exclude=("verify",)):            # version 1 drafted; its check waits in the queue
        pass
    v1 = db.latest_packet(job_id)
    assert v1["version"] == 1 and v1["truth"] is None
    pipeline.request_draft(job_id, notes="Shorter.")
    assert worker.run_one(kinds=("draft",))
    v2 = db.latest_packet(job_id)
    v1_check = db.q1("SELECT id FROM tasks WHERE kind='verify' AND status='queued' AND op_key=?", (f"packet:{v1['id']}",))
    v2_check = db.q1("SELECT id FROM tasks WHERE kind='verify' AND status='queued' AND op_key=?", (f"packet:{v2['id']}",))
    assert v1_check and v2_check                         # one check per version: neither swallowed the other
    db.x("UPDATE tasks SET priority=9999 WHERE id=?", (v1_check["id"],))
    assert worker.run_one(kinds=("verify",))             # the late check for version 1
    assert db.packet(v1["id"])["truth"]["checked_at"]    # kept on its own version
    assert db.packet(v2["id"])["truth"] is None
    assert not db.q("SELECT id FROM tasks WHERE kind='render' AND status='queued'")
    assert db.job(job_id)["status"] != "ready" and announced == []
    assert db.events(job_id)[-1]["kind"] == "stale_result"
    worker.drain()
    assert db.job(job_id)["status"] == "ready" and announced == [job_id]
    assert db.packet(v2["id"])["files"]


def test_a_late_file_build_for_an_older_version_publishes_nothing(cfg, monkeypatch):
    announced = []
    monkeypatch.setattr(notify, "packet_ready", lambda job, cfg, blocking=0, packet_id=None: announced.append(job["id"]))
    job_id = new_job(cfg)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    v1 = db.latest_packet(job_id)
    announced.clear()
    pipeline.request_draft(job_id)
    Worker(cfg, engine=MockEngine(cfg)).run_one(kinds=("draft",))
    db.update("jobs", job_id, {"status": "new"})
    pipeline.finish_packet(job_id, cfg, packet_id=v1["id"])
    assert announced == [] and db.job(job_id)["status"] == "new"


def test_two_answer_drafts_at_once_keep_both_answers(cfg, approved):
    second = {"done": False}

    def slow_answer(prompt):
        # While this model call "runs", another pasted question is answered and stored.
        if not second["done"]:
            second["done"] = True
            tailor.draft_answers(approved, MockEngine(cfg, responses={"answer": {"answers": [
                {"id": "asked-new", "answer": "Second answer.", "source_ids": [], "needs_user": True, "note": ""}]}}),
                cfg, extra_question="Second question?")
        return {"answers": [{"id": "asked-new", "answer": "First answer.", "source_ids": [], "needs_user": True,
                             "note": ""}]}
    tailor.draft_answers(approved, MockEngine(cfg, responses={"answer": slow_answer}), cfg,
                         extra_question="First question?")
    answers = db.latest_packet(approved)["answers"]
    assert {a["label"] for a in answers.values()} == {"First question?", "Second question?"}
    assert sorted(answers) == ["asked-1", "asked-2"]


# ---- files follow what they print -----------------------------------------------------------------

def test_files_are_rebuilt_when_the_bank_details_they_print_change(cfg, approved):
    p = db.latest_packet(approved)
    files = render.ensure_rendered(p["id"], cfg)
    assert files["inputs"] and render.ensure_rendered(p["id"], cfg)["rendered_at"] == files["rendered_at"]
    edit_profile(cfg, lambda prof: prof["education"][0].update(institution="Example University"))
    rebuilt = render.ensure_rendered(p["id"], cfg)
    assert rebuilt["inputs"] != files["inputs"]


# ---- upgrade from the published v0.4.0 --------------------------------------------------------------

def test_a_v0_4_0_database_upgrades_in_place_and_asks_for_a_fresh_approval(cfg, tmp_path):
    path = tmp_path / "old" / "headstart.db"
    path.parent.mkdir()
    old = sqlite3.connect(path)
    old.executescript((FIXTURES / "schema_v0_4_0.sql").read_text())
    now = now_iso()
    resume = '{"headline": "Clinical systems analyst", "summary": {"text": "Runs clinic interviews.", "source_ids": []}, "experiences": []}'
    for jid, status in ((1, "approved"), (2, "filled"), (3, "applied"), (4, "ready")):
        old.execute("INSERT INTO jobs (id, uid, source, company, title, first_seen_at, status, applied_at, url) "
                    "VALUES (?, ?, 'manual', 'Acme', 'Analyst', ?, ?, ?, 'https://example.com/a')",
                    (jid, f"u{jid}", now, status, now if status == "applied" else None))
        old.execute("INSERT INTO packets (job_id, version, resume, letter, created_at, truth) VALUES (?, 1, ?, '{}', ?, ?)",
                    (jid, resume, now, '{"flags": [], "checked_at": "%s", "seen": {}}' % now))
        old.execute("INSERT INTO events (job_id, ts, kind, detail) VALUES (?, ?, 'status:approved', NULL)", (jid, now))
        old.execute("INSERT INTO tasks (kind, job_id, status, created_at) VALUES ('render', ?, 'queued', ?)", (jid, now))
    old.commit()
    old.close()

    db.init(path)
    db.init(path)                                                       # idempotent
    cols = {r["name"] for r in db.q("PRAGMA table_info(tasks)")}
    assert "op_key" in cols and db.scalar("SELECT COUNT(*) FROM approvals") == 0
    notes = db.q("SELECT job_id FROM events WHERE kind='approval_needs_review' ORDER BY job_id")
    assert [n["job_id"] for n in notes] == [1, 2]                       # once each, approved and prefilled only
    assert [j["status"] for j in db.q("SELECT status FROM jobs ORDER BY id")] == ["approved", "filled", "applied", "ready"]
    assert db.scalar("SELECT COUNT(*) FROM events WHERE kind='status:approved'") == 4      # history kept
    # Old queued work with no packet id still runs (and still enqueues: new keys never swallow it).
    assert db.enqueue("render", 1) is None and db.enqueue("render", 1, key="packet:1") is not None
    for jid in (1, 2):
        st = approval.state(db.job(jid), db.latest_packet(jid), cfg)
        assert st["kind"] == "legacy" and "approve it again" in st["message"]
        assert not approval.authorize(jid, cfg)["ok"]


# ---- the filler asks again right before typing ------------------------------------------------------

class _Page:
    def __init__(self, on_goto):
        self.on_goto, self.url, self.main_frame, self.frames = on_goto, "", None, []

    def goto(self, url, **kw):
        self.url = url
        self.on_goto()

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def is_closed(self):
        return True

    def evaluate(self, *a, **k):
        return ""


class _PW:
    def __init__(self, page):
        self.page = page
        self.chromium = self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def launch_persistent_context(self, *a, **k):
        page = self.page

        class Ctx:
            pages = [page]

            def close(self):
                pass
        return Ctx()


def test_a_change_made_while_the_browser_opens_is_never_typed(cfg, approved, monkeypatch):
    import playwright.sync_api
    typed = []
    page = _Page(on_goto=lambda: edit_profile(cfg, lambda p: p["identity"].update(email="changed@example.com")))
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: _PW(page))
    monkeypatch.setattr(filler, "execute", lambda page, plan: typed.append(plan) or filler.Report())
    monkeypatch.setattr(filler, "show_banner", lambda page, report: None)
    report = filler.prefill_job(approved, cfg)
    assert typed == [] and "stopped before typing" in report.blocked
    assert db.events(approved)[-1]["kind"] == "prefill_refused"
    assert db.job(approved)["status"] == "approved"                     # not marked as filled


def test_an_unchanged_approval_types_the_approved_values(cfg, approved, monkeypatch):
    import playwright.sync_api
    seen, typed = [], []
    page = _Page(on_goto=lambda: None)
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: _PW(page))

    def plan(pg, data, policy, intended=None):
        seen.append((data, policy, intended))
        pl = filler.Plan(url=pg.url, policy=policy)
        pl.steps.append(filler.Step(frame=0, i=0, field="Email", key="email", action="type", shown="email",
                                    value=data["email"]))
        return pl
    monkeypatch.setattr(filler, "plan_page", plan)
    monkeypatch.setattr(filler, "show_plan", lambda pg, pl: True)
    monkeypatch.setattr(filler, "wait_for_go", lambda pg, seconds: "go")
    monkeypatch.setattr(filler, "execute", lambda pg, pl: typed.append(pl) or filler.Report(filled=["email"]))
    monkeypatch.setattr(filler, "show_banner", lambda page, report: None)
    filler.prefill_job(approved, cfg)
    data, policy, intended = seen[0]
    assert data["email"] == "pat@example.com" and data["resume_file"]
    assert policy == filler.CONTACT_ONLY and intended == "https://boards.greenhouse.io/acme/jobs/1"
    assert len(typed) == 1 and db.job(approved)["status"] == "filled"
