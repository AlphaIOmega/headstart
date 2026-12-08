"""Dashboard: sign-in gate, pages render, editing and approval rules."""
import re
import pytest
from fastapi.testclient import TestClient

from headstart import db, pipeline, truth
from headstart.llm import MockEngine
from headstart.web.app import make_app
from headstart.worker import Worker

from helpers import approve, latest_id, page_approval_form

DESC = "Run technical discovery and demos. Remote anywhere in the United States."


@pytest.fixture()
def ready_job(cfg):
    # Every line gets a verdict (a line the model skips is blocked as unchecked); only the summary fails.
    verdicts = lambda prompt: {"items": [
        {"key": k, "verdict": "unsupported" if k == "summary" else "supported", "note": "not backed" if k == "summary" else ""}
        for k in re.findall(r"^key: (\S+)$", prompt, re.M)]}
    job_id = pipeline.add_manual(cfg, "https://example.com/j", "Acme", "Solutions Engineer", "Remote - US", DESC)
    Worker(cfg, engine=MockEngine(cfg, responses={"verify": verdicts})).drain()
    return job_id


def test_password_gate(cfg):
    cfg["dashboard"]["password"] = "s3cret"
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.get("/").status_code == 303 and "/login" in c.get("/").headers["location"]
    assert c.post("/job/1/skip").status_code == 401
    assert c.get("/health").json()["ok"] is True
    assert c.post("/login", data={"password": "wrong"}).status_code == 401
    r = c.post("/login", data={"password": "s3cret", "next": "//evil.example"})
    assert r.status_code == 303 and r.headers["location"] == "/today"
    assert c.get("/").status_code == 200


def test_login_locks_after_repeated_failures(cfg):
    cfg["dashboard"]["password"] = "s3cret"
    c = TestClient(make_app(cfg), follow_redirects=False)
    for _ in range(5):
        c.post("/login", data={"password": "nope"})
    assert c.post("/login", data={"password": "s3cret"}).status_code == 429


def test_every_page_renders(cfg, ready_job):
    c = TestClient(make_app(cfg))
    for path in ("/", "/partial/inbox", "/pipeline", "/pipeline?status=ready&q=acme", "/sources", "/insights",
                 f"/job/{ready_job}", f"/job/{ready_job}?v=1", f"/job/{ready_job}/apply", f"/review/{ready_job}"):
        r = c.get(path)
        assert r.status_code == 200, path
    assert "Solutions Engineer" in c.get("/").text
    assert c.get("/job/99999").status_code == 404


def test_flag_buttons_say_what_each_does(cfg, ready_job):
    page = TestClient(make_app(cfg)).get(f"/job/{ready_job}").text
    assert "use it in this packet only" in page and "save it for future drafts" in page
    assert "It is accurate as written" not in page


def test_flagged_packet_cannot_be_approved_until_settled(cfg, ready_job):
    c = TestClient(make_app(cfg), follow_redirects=False)
    form = page_approval_form(c, ready_job)                     # the page offers the form, with the button disabled
    assert form and form["packet_id"] == latest_id(ready_job)
    assert c.post(f"/job/{ready_job}/approve", data=form).status_code == 409
    assert c.post(f"/job/{ready_job}/prefill").status_code == 409
    r = c.post(f"/job/{ready_job}/edit", data={"key": "summary", "text": "  My own   summary. ",
                                                "packet_id": latest_id(ready_job)})
    assert r.json()["text"] == "My own summary." and r.json()["blocking"] == 0 and r.json()["gate"] == []
    p = db.latest_packet(ready_job)
    assert p["resume"]["summary"]["text"] == "My own summary." and p["stale"] == 1
    assert c.post(f"/job/{ready_job}/approve", data=form).status_code == 409        # the revision it showed is gone
    assert r.json()["revision"] != form["revision"]
    r = c.post(f"/job/{ready_job}/approve", data={**form, "revision": r.json()["revision"]})
    assert r.status_code == 303 and r.headers["location"].endswith("/apply")
    assert db.job(ready_job)["status"] == "approved"


def test_confirm_can_save_the_fact_to_the_bank(cfg, ready_job):
    from headstart.config import load_profile
    c = TestClient(make_app(cfg))
    r = c.post(f"/job/{ready_job}/confirm", data={"key": "summary", "save_fact": "1", "packet_id": latest_id(ready_job)})
    assert r.json()["blocking"] == 0 and r.json()["fact_id"].startswith("fact-")
    assert len(load_profile(cfg)["confirmed_facts"]) == 1


def test_downloads_and_tracking(cfg, ready_job):
    c = TestClient(make_app(cfg), follow_redirects=False)
    r = c.get(f"/job/{ready_job}/file/resume_docx")
    assert r.status_code == 200 and "Pat_Example_Resume_Acme.docx" in r.headers["content-disposition"]
    assert c.get(f"/job/{ready_job}/file/passwd").status_code == 404
    c.post(f"/job/{ready_job}/submitted")
    job = db.job(ready_job)
    assert job["status"] == "applied" and job["follow_up_at"]
    c.post(f"/job/{ready_job}/outcome", data={"outcome": "interview", "notes": "Phone screen Tuesday"})
    assert db.job(ready_job)["outcome"] == "interview"


def test_regenerate_can_save_lasting_guidance(cfg, ready_job):
    c = TestClient(make_app(cfg), follow_redirects=False)
    c.post(f"/job/{ready_job}/regenerate", data={"notes": "Never mention the marathon.", "remember": "1"})
    assert "Never mention the marathon." in cfg.path("guidance").read_text()
    task = db.q1("SELECT * FROM tasks WHERE kind='draft' AND status='queued'")
    assert task["payload"]["notes"] == "Never mention the marathon."


def test_add_role_by_hand(cfg):
    c = TestClient(make_app(cfg), follow_redirects=False)
    r = c.post("/sources/job", data={"url": "https://www.linkedin.com/jobs/view/1", "company": "Beta",
                                     "title": "Sales Engineer", "location": "Remote", "description": DESC})
    assert r.status_code == 303 and "/job/" in r.headers["location"]
    job = db.q1("SELECT * FROM jobs WHERE company='Beta'")
    assert job["manual"] == 1 and db.q1("SELECT * FROM tasks WHERE job_id=?", (job["id"],))["kind"] == "score"
