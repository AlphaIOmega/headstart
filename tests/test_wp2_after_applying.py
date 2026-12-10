"""WP2: after applying. One timeline of what the person did or confirmed, a suggested reply handled where the
application is (Confirm, Choose a different application, Dismiss) with its evidence, interviews with prep and
debrief beside them, offers compared in context, logging a role applied to independently, and possible
duplicates suggested but never merged without the person."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from headstart import db, interviews, jobsview, pay, pipeline, security, timeline
from headstart.util import now_iso
from headstart.web.app import make_app

DESC = "Run technical discovery and demos with hospital IT teams. Okta experience required. Remote in the US."


def applied(cfg, n=1, company=None):
    job_id = pipeline.add_manual(cfg, f"https://example.com/{n}", company or f"Acme {n}", "Solutions Engineer", "Remote - US", DESC)
    db.update("jobs", job_id, {"status": "applied", "applied_at": "2026-12-01T17:00:00+00:00",
                               "follow_up_at": (datetime.now() + timedelta(days=4)).astimezone().isoformat()})
    db.event(job_id, "confirmed_applied", "you confirmed you submitted the application")
    return job_id


def reply(job_id, kind="interview", outcome="interview", subject="Next steps with Acme"):
    return db.insert("emails", {"msg_id": f"m{job_id}-{kind}-{subject}", "received_at": now_iso(), "sender": "talent@acme.example",
                                "sender_domain": "acme.example", "subject": subject, "snippet": "We would like to set up a call.",
                                "job_id": job_id, "kind": kind, "confidence": 0.8, "method": "rules",
                                "proposed_outcome": outcome, "status": "pending", "created_at": now_iso()})


@pytest.fixture()
def c(cfg):
    return TestClient(make_app(cfg), follow_redirects=False)


def test_the_timeline_lists_only_what_the_person_did_or_confirmed_then_what_is_next(cfg, c):
    job_id = applied(cfg)
    db.event(job_id, "confirmation_suggested", "the page said thank you")
    db.event(job_id, "prefilled", "prefill session")
    assert [t["kind"] for t in timeline.build(db.job(job_id), cfg)["next"]] == ["followup"]
    assert "Next follow-up" in c.get(f"/job/{job_id}").text
    when = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    interviews.add(job_id, when, cfg, kind="screen", with_whom="Dana")
    tl = timeline.build(db.job(job_id), cfg)
    texts = [t["what"] for t in tl["past"]]
    assert texts[0] == "Added by you" and "You confirmed you submitted" in texts
    assert not any("Prefill" in t for t in texts)                          # a browser launch is not a step taken
    assert any("not a submission until you confirm" in t for t in texts)
    assert [t["kind"] for t in tl["next"]] == ["interview"]                # an interview stops follow-up reminders
    html = c.get(f"/job/{job_id}").text
    assert "Timeline" in html and "Recruiter screen with Dana" in html and "Next follow-up" not in html


def test_a_suggested_reply_is_confirmed_where_the_application_is(cfg, c):
    job_id = applied(cfg)
    eid = reply(job_id)
    html = c.get(f"/job/{job_id}").text
    assert "A reply to confirm" in html and "We would like to set up a call." in html     # the evidence
    assert "Confirm: interview" in html and "Choose a different application" not in html  # only one application
    assert db.job(job_id)["outcome"] is None                                # nothing changed by showing it
    r = c.post(f"/replies/{eid}/confirm", data={"back": f"/job/{job_id}#track"})
    assert r.headers["location"].startswith(f"/job/{job_id}?msg=") and r.headers["location"].endswith("#track")
    assert db.job(job_id)["outcome"] == "interview"
    assert any(t["what"].startswith("Reply you confirmed") for t in timeline.build(db.job(job_id), cfg)["past"])


def test_dismiss_changes_nothing_and_a_reply_can_move_to_another_application(cfg, c):
    a, b = applied(cfg, 1), applied(cfg, 2, "Beta Co")
    e1 = reply(a, subject="one")
    assert "Choose a different application" in c.get(f"/job/{a}").text
    c.post(f"/replies/{e1}/dismiss", data={"back": f"/job/{a}#track"})
    assert db.job(a)["outcome"] is None and db.q1("SELECT status FROM emails WHERE id=?", (e1,))["status"] == "dismissed"
    e2 = reply(a, subject="two")
    r = c.post(f"/replies/{e2}/reassign", data={"job_id": b, "back": f"/job/{a}#track"})
    assert r.headers["location"].startswith(f"/job/{b}?msg=") and r.headers["location"].endswith("#track")
    assert db.job(a)["outcome"] is None and db.job(b)["outcome"] is None   # moved, not confirmed
    assert "A reply to confirm" in c.get(f"/job/{b}").text
    assert c.post(f"/replies/{e2}/dismiss", data={"back": "https://evil.example/"}).headers["location"].startswith("/replies")


def test_interviews_sit_next_to_their_prep_and_debrief(cfg, c):
    job_id = applied(cfg)
    past = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    soon = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    old, new = interviews.add(job_id, past, cfg, kind="screen"), interviews.add(job_id, soon, cfg, kind="hiring_manager")
    html = c.get(f"/job/{job_id}").text
    assert f'href="/job/{job_id}/prep#iv{new}">Prep</a>' in html
    assert f'href="/job/{job_id}/prep#iv{old}">Write the debrief</a>' in html
    c.post(f"/interviews/{old}/debrief", data={"debrief": "Went well", "rating": "4"})
    assert "Debrief (saved)" in c.get(f"/job/{job_id}").text
    assert any(t["what"].startswith("Debrief saved: rated 4/5") for t in timeline.build(db.job(job_id), cfg)["past"])


def test_an_offer_is_compared_beside_the_others_on_the_application(cfg, c):
    a, b = applied(cfg, 1), applied(cfg, 2, "Beta Co")
    db.update("jobs", a, {"outcome": "offer"})
    html = c.get(f"/job/{a}").text
    assert "Record this offer" in html and f'href="/pay?job_id={a}#offers"' in html
    assert 'value="Acme 1"' in c.get(f"/pay?job_id={a}").text              # the form starts from this application
    pay.save_offer({"job_id": str(a), "company": "Acme 1", "base": "120000", "variable": "20000", "signing": "10000"})
    pay.save_offer({"job_id": str(b), "company": "Beta Co", "base": "130000"})
    html = c.get(f"/job/{a}").text
    assert "$140,000</b> a year ongoing" in html and "$150,000 the first year" in html
    assert "Beside your other offers" in html and "Beta Co" in html


def test_a_role_applied_to_on_your_own_is_logged_with_its_date(cfg, c):
    job_id = pipeline.add_manual(cfg, "https://example.com/own", "Gamma", "Solutions Engineer", "Remote", DESC)
    assert "I applied on my own" in c.get(f"/job/{job_id}").text
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    assert "future" in c.post(f"/job/{job_id}/submitted", data={"own": "1", "applied_on": tomorrow}).headers["location"]
    assert db.job(job_id)["status"] != "applied"
    day = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    c.post(f"/job/{job_id}/submitted", data={"own": "1", "applied_on": day})
    j = db.job(job_id)
    assert j["status"] == "applied" and datetime.fromisoformat(j["applied_at"]).astimezone().strftime("%Y-%m-%d") == day
    assert "Gamma" in c.get("/applications").text
    assert any(t["what"] == "You confirmed you submitted" for t in timeline.build(j, cfg)["past"])


def test_duplicates_are_suggested_and_merged_only_when_chosen(cfg, c):
    a = pipeline.add_manual(cfg, "https://example.com/a", "Delta", "Solutions Engineer", "Remote", DESC)
    b = pipeline.add_manual(cfg, "https://example.com/b", "Delta", "Solutions Engineer ", "Remote - US", DESC)
    other = pipeline.add_manual(cfg, "https://example.com/c", "Delta", "Account Executive", "Remote", DESC)
    assert [d["id"] for d in jobsview.duplicates(db.job(b))] == [a]
    html = c.get(f"/job/{b}").text
    assert "This may be the same role as" in html and "Nothing is merged unless you choose" in html
    assert db.job(a)["archived_at"] is None and db.job(b)["archived_at"] is None
    c.post(f"/job/{b}/duplicate/{a}", data={"choice": "different"})
    assert jobsview.duplicates(db.job(b)) == [] and jobsview.duplicates(db.job(a)) == []
    db.x("DELETE FROM kv WHERE k LIKE 'notdup:%'")
    r = c.post(f"/job/{b}/duplicate/{a}", data={"choice": "keep_other"})
    assert r.headers["location"] == f"/job/{a}?undo={b}&did=archived"
    assert db.job(b)["archived_at"] and db.job(a)["archived_at"] is None and db.job(other)["archived_at"] is None
    c.post(f"/job/{b}/restore", data={"back": "/jobs"})                    # Undo
    assert db.job(b)["archived_at"] is None


def test_phone_triage_can_handle_replies_but_not_record_offers(cfg):
    for path in ("/replies/3/confirm", "/replies/3/dismiss", "/replies/3/reassign", "/job/3/followup/snooze"):
        assert security.remote_may("POST", path), path
    for path in ("/pay/offer", "/job/3/duplicate/4", "/job/3/submitted"):
        assert not security.remote_may("POST", path), path
