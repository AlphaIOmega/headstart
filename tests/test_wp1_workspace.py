"""WP1: Today (one next action, a short queue), Jobs (New / Saved / Snoozed / Archived with reasons, search,
filters, Add job, reversible actions), Applications, Settings capabilities, back-navigation that returns to the
exact list, the two ways to start Setup, an isolated sample, and the match explanation with skip reasons kept
apart from changing the search."""
import html as htmllib
import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from headstart import db, interviews, jobsview, llm, notify, onboarding as ob, pipeline, security
from headstart.config import make_config
from headstart.llm import MockEngine
from headstart.web.app import make_app
from headstart.worker import Worker

DESC = ("Run technical discovery and demos with hospital IT teams. Experience with single sign-on and identity "
        "platforms such as Okta is required. Remote anywhere in the United States.")


def role(cfg, n=1, draft=True, **fields):
    job_id = pipeline.add_manual(cfg, f"https://example.com/{n}", f"Acme {n}", "Solutions Engineer", "Remote - US", DESC)
    if draft:
        Worker(cfg, engine=MockEngine(cfg)).drain()
    if fields:
        db.update("jobs", job_id, fields)
    return job_id


@pytest.fixture()
def fresh(tmp_path, neutral):
    """A brand-new install: no settings file, no career bank, nothing connected."""
    (tmp_path / "config").mkdir()
    c = make_config({"paths": {k: str(tmp_path / "config" / f) for k, f in (
        ("profile", "profile.yaml"), ("answers", "answers.yaml"), ("guidance", "guidance.md"),
        ("companies", "companies.yaml"), ("areas", "areas.yaml"), ("variants", "variants.yaml"),
        ("equity", "equity.yaml"))} | {"data": str(tmp_path / "data")}})
    db.init(c.db_path)
    return c


@pytest.fixture()
def c(cfg):
    return TestClient(make_app(cfg), follow_redirects=False)


def current_nav(html):
    return re.findall(r'<a href="([^"]+)" class="on" aria-current="page">', html.split("<main")[0])


# ---- navigation ------------------------------------------------------------------------------------------------

def test_the_four_working_destinations_are_named_and_marked(cfg, c):
    html = c.get("/jobs").text
    nav = html.split("<main")[0]
    for label in (">Today<", ">Jobs<", ">Applications<"):
        assert label in nav
    assert current_nav(html) == ["/jobs"]
    assert current_nav(c.get("/applications").text) == ["/applications"]
    assert current_nav(c.get("/pipeline?status=applied").text) == ["/applications"]   # old links still work
    assert c.get("/").status_code == 200 and "Screening board" in c.get("/").text
    assert current_nav(c.get("/jobs/watchlist").text) == ["/jobs"]
    settings = c.get("/settings").text
    for cap in ("Watching", "Drafting", "Exporting", "Prefilling"):
        assert f"<h3>{cap} " in settings
    assert 'href="/system#access"' in settings and 'href="/system"' in settings


def test_a_role_opened_from_a_list_marks_that_section_and_goes_back_to_it(cfg, c):
    job_id = role(cfg)
    origin = "/applications?show=waiting&q=acme"
    html = c.get(f"/job/{job_id}", params={"from": origin}).text
    assert current_nav(html) == ["/applications"]
    assert f'href="{origin.replace("&", "&amp;")}"' in html and "← Applications" in html
    html = c.get(f"/job/{job_id}", params={"from": "/jobs?view=saved&f=fit"}).text
    assert current_nav(html) == ["/jobs"] and "← Jobs" in html
    html = c.get(f"/job/{job_id}", params={"from": "//evil.example/x"}).text
    assert "evil.example" not in html                                      # only this dashboard's own lists
    assert 'data-list="/jobs?view=new"' in c.get("/jobs?view=new").text      # the list knows its own address


# ---- Jobs ------------------------------------------------------------------------------------------------------

def test_rows_carry_one_reason_one_state_and_explicit_unknowns(cfg, c):
    role(cfg)
    html = c.get("/jobs").text
    assert "Good fit: discovery and integrations line up" in html           # the reason it surfaced
    assert "Version 1 can be reviewed and approved" in html                 # its state, in the brief's words
    assert "pay not stated" in html and "Seen" in html
    assert 'href="/sources#add">Add job</a>' in html and 'name="q"' in html and 'value="fit"' in html


def test_save_snooze_archive_and_undo_move_a_role_between_views(cfg, c):
    a, b = role(cfg, 1), role(cfg, 2)
    assert jobsview.counts()["new"] == 2
    c.post(f"/job/{a}/save", data={"back": "/jobs"})
    assert [j["id"] for j in jobsview.listing(cfg, "saved")] == [a]
    tomorrow = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
    assert c.post(f"/job/{b}/snooze", data={"until": tomorrow, "back": "/jobs"}).status_code == 303
    assert jobsview.counts()["new"] == 0 and jobsview.counts()["snoozed"] == 1
    assert "Snoozed until" in c.get("/jobs?view=snoozed").text
    r = c.post(f"/job/{b}/snooze", data={"until": "2020-01-01", "back": "/jobs"})
    assert "after today" in r.headers["location"].replace("%20", " ")
    c.post(f"/job/{b}/snooze", data={"until": "", "back": "/jobs"})          # wake it
    r = c.post(f"/job/{b}/archive", data={"back": "/jobs?view=new"})
    assert r.headers["location"] == f"/jobs?view=new&undo={b}&did=archived"
    page = c.get(r.headers["location"]).text
    assert "Archived: Solutions Engineer at Acme 2." in page and f'action="/job/{b}/restore"' in page
    assert [j["id"] for j in jobsview.listing(cfg, "archived")] == [b]
    c.post(f"/job/{b}/restore", data={"back": "/jobs"})
    assert db.job(b)["archived_at"] is None and b in [j["id"] for j in jobsview.listing(cfg, "new")]


def test_undo_after_skip_puts_the_role_back_where_it_was(cfg, c):
    job_id = role(cfg)
    assert db.job(job_id)["status"] == "ready"
    r = c.post(f"/job/{job_id}/skip", data={"reason_kind": "level", "reason": "too senior", "back": "/jobs"})
    assert db.job(job_id)["status"] == "skipped" and db.job(job_id)["skip_reason"] == "wrong seniority; too senior"
    assert "Undo" in c.get(r.headers["location"]).text
    c.post(f"/job/{job_id}/restore", data={"back": "/jobs"})
    assert db.job(job_id)["status"] == "ready" and db.job(job_id)["skip_reason"] is None


def test_an_empty_jobs_view_says_why_before_it_is_empty(cfg, c):
    assert "Choose where to look" in c.get("/jobs").text
    db.insert("boards", {"key": "greenhouse:acme", "company": "Acme", "source": "greenhouse", "board": "acme", "active": 1})
    assert "Checking 1 board" in c.get("/jobs").text
    db.x("UPDATE boards SET failures=5, last_try_at=?", (datetime.now().isoformat(),))
    html = c.get("/jobs").text
    assert "This board needs a manual check" in html and "Open careers pages" in html
    db.x("UPDATE boards SET failures=0, last_ok_at=?", (datetime.now().isoformat(),))
    assert "No new roles right now" in c.get("/jobs").text


def test_applications_lists_confirmed_submissions_with_their_next_step(cfg, c):
    job_id = role(cfg)
    db.update("jobs", job_id, {"status": "applied", "applied_at": "2026-12-07T15:00:00+00:00",
                               "follow_up_at": "2026-12-01T00:00:00+00:00"})
    html = c.get("/applications").text
    assert "Submitted on" in html and "follow up due" in html and f"/job/{job_id}?from=" in html
    assert "Submitted on" not in c.get("/applications?show=offer").text
    assert 'href="/jobs?view=archived"' in html and 'href="/pipeline"' in html


# ---- Today -----------------------------------------------------------------------------------------------------

def test_today_leads_with_one_next_action_and_explains_the_order(cfg, c):
    job_id = role(cfg, 1)
    html = c.get("/today").text
    assert '<h1 id="next-h">Acme 1: version 1 can be reviewed and approved</h1>' in html and "Why this first" in html
    assert "Review and approve version 1" in html
    assert 'href="/jobs">See all jobs</a>' in html
    other = role(cfg, 2)
    db.update("jobs", other, {"status": "applied", "applied_at": datetime.now().isoformat()})
    when = (datetime.now() + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")
    interviews.add(other, when, cfg, kind="phone")
    html = c.get("/today").text
    assert '<h1 id="next-h">Interview' in html and "An interview within a day comes first." in html
    assert '<h2 id="queue-h">Then</h2>' in html and "Acme 1: version 1 can be reviewed and approved" in html.split('id="queue-h"')[1]


def test_today_says_drafting_is_off_once_with_what_to_do(cfg, c):
    ob.finish()                                                            # a returning user whose AI is gone
    cfg["ai"]["engine"] = "none"
    html = c.get("/today").text
    assert html.count("Drafting is off") == 1 and 'href="/setup/ai">Connect AI</a>' in html
    assert "Prepare applications" in html


# ---- Setup: two ways in, and a sample ------------------------------------------------------------------------------

def test_watch_only_reaches_a_useful_role_without_a_phone_or_a_model(fresh, monkeypatch):
    monkeypatch.setattr(llm, "build_engine", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AI")))
    c = TestClient(make_app(fresh), follow_redirects=False)
    assert c.get("/setup").headers["location"] == "/setup/start"
    assert c.post("/setup/start", data={"mode": "watch"}).headers["location"] == "/setup/watch"
    assert "Add at least one job title" in c.post("/setup/watch", data={"core": ""}).headers["location"].replace("%20", " ")
    r = c.post("/setup/watch", data={"core": "staff accountant, gl accountant", "remote": "1",
                                     "job_url": "https://careers.example.com/123", "job_company": "Mile High Supply",
                                     "job_title": "Staff Accountant", "job_location": "Denver, CO",
                                     "job_text": "Close the books monthly. NetSuite experience preferred."})
    assert r.status_code == 303 and r.headers["location"].startswith("/job/")
    assert ob.is_done(fresh) and fresh["search"]["titles"]["core"] == ["staff accountant", "gl accountant"]
    assert c.get("/today").status_code == 200
    jobs = c.get("/jobs").text
    assert "Staff Accountant" in jobs and "Drafting is off" in jobs
    assert db.scalar("SELECT COUNT(*) FROM outbox WHERE status IN ('queued','sent')") == 0


def test_the_sample_changes_nothing_sends_nothing_and_asks_no_ai(fresh, monkeypatch):
    monkeypatch.setattr(llm, "build_engine", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AI")))
    monkeypatch.setattr(notify, "send", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no push")))
    c = TestClient(make_app(fresh), follow_redirects=False)
    tables = ("jobs", "events", "packets", "outbox", "notifications", "tasks")
    before = {t: db.scalar(f"SELECT COUNT(*) FROM {t}") for t in tables}
    settings_before = fresh.config_file.stat().st_mtime if fresh.config_file.exists() else None
    html = c.get("/setup/demo").text
    assert "<b>Sample.</b>" in html and html.count('<span class="tag">Sample</span>') == 4
    assert "Requirements met" in html and "Could rule it out" in html and "From the posting" in html
    assert "Exceeded a $1.2M sales quota" in html and "Confirm for this application" in html
    assert {t: db.scalar(f"SELECT COUNT(*) FROM {t}") for t in tables} == before
    assert (fresh.config_file.stat().st_mtime if fresh.config_file.exists() else None) == settings_before


# ---- match explanation and skip reasons ----------------------------------------------------------------------------

def test_the_job_page_explains_the_match_with_the_posting_and_the_confirmed_fact(cfg, c):
    job_id = role(cfg)
    html = c.get(f"/job/{job_id}").text
    assert "Requirements met" in html and "Uncertain" in html
    assert "Your career bank" in html and "Run requirements interviews" in html
    assert "not a judgement of whether you qualify" in html


def test_skipping_and_changing_the_search_are_separate_choices(cfg, c):
    job_id = role(cfg)
    html = htmllib.unescape(c.get(f"/job/{job_id}").text)
    assert "Skip this job" in html and "Change my search (a separate choice)" in html
    assert 'Stop showing roles titled exactly "Solutions Engineer".' in html
    before = list(cfg["search"]["titles"]["exclude"])
    r = c.post("/search/change", data={"job_id": job_id, "key": "exclude_title"})
    assert r.status_code == 303 and "was not skipped" in r.headers["location"].replace("%20", " ")
    assert cfg["search"]["titles"]["exclude"] == before + [r"^solutions\ engineer$"]
    assert db.job(job_id)["status"] == "ready"                              # the role itself is untouched
    assert c.post("/search/change", data={"job_id": job_id, "key": "exclude_title"}).status_code == 303
    assert cfg["search"]["titles"]["exclude"].count(r"^solutions\ engineer$") == 1


def test_another_device_may_sort_roles_but_not_change_the_search(cfg):
    assert all(security.remote_may("POST", f"/job/12/{a}") for a in ("save", "snooze", "archive", "restore", "skip"))
    assert not security.remote_may("POST", "/search/change")


def test_each_packet_state_has_its_own_words_and_action(cfg, c):
    from headstart import approval, today
    from headstart.apply import runs
    from tests.helpers import approve
    a, b, d = role(cfg, 1), role(cfg, 2), role(cfg, 3)
    p = db.latest_packet(a)
    db.update("packets", p["id"], {"truth": {}})                            # not fact-checked yet
    assert jobsview.state(db.job(a), cfg)[0] == "Packet v1 needs review"
    assert jobsview.state(db.job(b), cfg)[0] == "Version 1 can be reviewed and approved"
    approve(c, cfg, b)
    assert today.annotate_submit(db.job(b), cfg)["row_state"] == "open the apply kit"
    pb = db.latest_packet(b)                                                # an edit after approval
    c.post(f"/job/{b}/edit", data={"key": f"exp:{pb['resume']['experiences'][0]['id']}:0", "text": "Changed after approval.",
                                   "packet_id": str(pb["id"])}, headers={"Accept": "application/json"})
    row = today.annotate_submit(db.job(b), cfg)
    assert (row["row_state"], row["row_href"]) == ("review the updated version", f"/job/{b}/diff")
    approve(c, cfg, d)
    pd = db.latest_packet(d)
    rid = runs.start(d, pd["id"], approval.snapshot(db.job(d), pd, cfg)["revision"], "https://example.com/apply", True, True)
    runs.finish(rid, "partial", counts={"filled": 3, "left": 2})
    db.set_status(d, "filled")
    assert today.annotate_submit(db.job(d), cfg)["row_state"] == "3 fields filled. Review before submitting"
