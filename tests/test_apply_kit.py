"""A2 on the dashboard: the apply kit previews what prefill would send, asks separately about files, labels
draft exports, and records submission and used answers only on the candidate's word."""
import re

import pytest
from fastapi.testclient import TestClient

from headstart import answerlib, approval, db, pipeline, tailor
from headstart.apply import filler, runs
from headstart.llm import MockEngine
from headstart.web.app import make_app
from headstart.worker import Worker

from helpers import approve

DESC = "Run technical discovery and demos. Remote anywhere in the United States."


def job(cfg, url="https://boards.greenhouse.io/acme/jobs/1", approved=True):
    job_id = pipeline.add_manual(cfg, url, "Acme", "Solutions Engineer", "Remote - US", DESC)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    if approved:
        assert approve(TestClient(make_app(cfg), follow_redirects=False), cfg, job_id).status_code == 303
    return job_id


@pytest.fixture(autouse=True)
def a_browser_is_assumed(monkeypatch):
    """These tests are about the prefill preview. Whether this machine has a browser (CI runners do not) is
    test_render_recovery's business, so the kit is shown as it is on a computer that has one."""
    from headstart import render
    monkeypatch.setattr(render, "browser_known_missing", lambda: False)


@pytest.fixture()
def c(cfg):
    return TestClient(make_app(cfg), follow_redirects=False)


def test_the_kit_previews_actual_values_destination_and_a_separate_file_choice(cfg, c):
    job_id = job(cfg)
    kit = c.get(f"/job/{job_id}/apply").text
    box = kit.split('id="prefill-box"')[1]
    assert "boards.greenhouse.io" in box and "a Greenhouse form" in box
    assert "pat@example.com" in box                                       # the actual value, before anything opens
    assert 'id="pf-files" value="1">' in box and "checked" not in box.split('id="pf-files"')[1].split(">")[0]
    assert 'id="pf-answers" value="1" checked' in box
    assert "Open employer application" in kit and kit.index("Open employer application") < kit.index("prefill-box")
    assert "It leaves for you" in box and "consent boxes and legal statements" in box


def test_an_unknown_site_offers_contact_details_only(cfg, c):
    job_id = job(cfg, url="https://careers.acme.example/jobs/1")
    box = c.get(f"/job/{job_id}/apply").text.split('id="prefill-box"')[1]
    assert 'id="pf-answers"' not in box and "fills contact details only" in box


def test_prefill_needs_the_revision_the_preview_showed(cfg, c, monkeypatch):
    started = []
    monkeypatch.setattr(filler, "prefill_job", lambda job_id, cfg, **kw: started.append(kw))
    job_id = job(cfg)
    p = db.latest_packet(job_id)
    r = c.post(f"/job/{job_id}/prefill", data={"packet_id": p["id"], "revision": "0" * 64},
               headers={"Accept": "application/json"})
    assert r.status_code == 409 and r.json()["conflict"] and not started
    rev = approval.authorize(job_id, cfg)["snapshot"]["revision"]
    r = c.post(f"/job/{job_id}/prefill", data={"packet_id": p["id"], "revision": rev, "files": "1", "answers": "1"})
    assert r.status_code == 200 and "types nothing until you press Fill" in r.json()["message"]
    for _ in range(100):
        if started:
            break
        import time
        time.sleep(0.02)
    assert started[0]["files"] is True and started[0]["answers"] is True and started[0]["revision"] == rev
    run = runs.latest(job_id)
    assert run["outcome"] == "opening" and run["files"] == 1 and run["scope"] == "answers"


def test_the_kit_reports_each_outcome_with_the_manual_kit_in_reach(cfg, c):
    job_id = job(cfg)
    p = db.latest_packet(job_id)
    run = runs.start(job_id, p["id"], "r", "https://boards.greenhouse.io/acme/jobs/1", False, False)
    cases = [
        ("blocked", "This page wants you to sign in or create an account first.", None,
         "Prefill stopped before typing: This page wants you to sign in or create an account first. Nothing was typed."),
        ("nothing_filled", "you cancelled before anything was typed", None,
         "Nothing was filled: you cancelled before anything was typed."),
        ("partial", "", {"filled": 3, "failed": 1, "uploaded": 0, "left": 4, "open_required": 1},
         "3 fields filled, 1 did not take, 4 left for you. Review the form before submitting."),
        ("filled", "", {"filled": 5, "failed": 0, "uploaded": 1, "left": 2, "open_required": 0},
         "5 fields filled. Review every field in that window, then submit it yourself."),
    ]
    for outcome, detail, counts, text in cases:
        runs.finish(run, outcome, detail, counts=counts)
        kit = c.get(f"/job/{job_id}/apply").text
        assert text in kit, outcome
        assert "Resume PDF" in kit and "Open employer application" in kit                  # manual path still there
    runs.update(run, outcome="waiting", finished_at=None)
    assert "closed without a result" in c.get(f"/job/{job_id}/apply").text              # nobody is running it


def test_exports_say_draft_or_old_unless_they_are_the_approved_version(cfg, c, monkeypatch):
    from headstart import render
    job_id = job(cfg, approved=False)
    name = lambda r: re.search(r'filename="?([^";]+)', r.headers["content-disposition"]).group(1)
    r = c.get(f"/job/{job_id}/file/resume_docx")
    assert r.status_code == 200 and name(r).startswith("DRAFT-v1_")
    assert "Draft resume DOCX" in c.get(f"/job/{job_id}/apply").text
    assert approve(c, cfg, job_id).status_code == 303
    r = c.get(f"/job/{job_id}/file/resume_docx")
    assert not name(r).startswith(("DRAFT", "OLD")) and name(r).endswith(".docx")
    kit = c.get(f"/job/{job_id}/apply").text
    assert "approved version 1" in kit and "plain names" in kit


def test_confirm_submitted_saves_only_the_answers_ticked_as_used(cfg, c):
    job_id = job(cfg)
    p = db.latest_packet(job_id)
    answers = {"q1": {"label": "Why do you want to work at Acme?", "answer": "Acme builds the kind of scheduling tools I have wanted to work on for years."},
               "q2": {"label": "Describe a hard project you led", "answer": "I moved a fictional bakery chain onto a new ordering system across nine shops."}}
    db.update("packets", p["id"], {"answers": answers})
    kit = c.get(f"/job/{job_id}/apply").text
    assert 'name="used" value="q1"' in kit and "Confirm submitted" in kit
    assert c.post(f"/job/{job_id}/submitted", data={"used": ["q2"]}).status_code == 303
    rows = answerlib.all_rows()
    assert [r["question"] for r in rows] == ["Describe a hard project you led"] and rows[0]["uses"] == 1
    assert db.job(job_id)["status"] == "applied"
    assert db.events(job_id)[-1]["kind"] == "answers_used"
    assert c.post(f"/job/{job_id}/answers/used", data={"used": ["q1", "q2"]}).status_code == 303
    rows = {r["question"]: r["uses"] for r in answerlib.all_rows()}
    assert rows == {"Describe a hard project you led": 2, "Why do you want to work at Acme?": 1}


def test_confirm_submitted_with_nothing_ticked_saves_nothing(cfg, c):
    job_id = job(cfg)
    assert c.post(f"/job/{job_id}/submitted").status_code == 303
    assert answerlib.all_rows() == [] and db.job(job_id)["status"] == "applied"
    assert "You confirmed you submitted this" in c.get(f"/job/{job_id}/apply").text
