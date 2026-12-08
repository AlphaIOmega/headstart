"""Work package 0 (design brief): workflow corrections that need no data change.

  - the review deck no longer approves; it opens the full review, and Next packet returns to the queue
  - navigation keeps its labels at every width, marks the current page in both bars, and has a skip link
  - times read honestly: "Seen" unless the board gave an exact posting time, and never "now ago"
  - empty and status text says only what is true (no phone promise without a phone, prefill wording)
  - a role approved before 0.5 is listed as needing approval, not as ready to submit
  - signing in with no destination lands on Today
"""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from headstart import db, pipeline
from headstart.llm import MockEngine
from headstart.util import iso_in, now_iso
from headstart.web.app import make_app
from headstart.worker import Worker

from helpers import approve

DESC = "Run technical discovery and demos. Remote anywhere in the United States."
STATIC = Path(__file__).resolve().parents[1] / "headstart" / "web" / "static"


def ready_job(cfg, n=1):
    job_id = pipeline.add_manual(cfg, f"https://example.com/{n}", f"Acme {n}", "Solutions Engineer", "Remote - US", DESC)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    return job_id


@pytest.fixture()
def client(cfg):
    return TestClient(make_app(cfg), follow_redirects=False)


def test_the_review_deck_has_no_approve_button_and_opens_the_full_review(cfg, client):
    a, b = ready_job(cfg, 1), ready_job(cfg, 2)
    deck = client.get("/today/review").text
    assert "/approve" not in deck and ">Approve<" not in deck
    assert f'href="/job/{a}?queue=review#job"' in deck and f'href="/job/{b}?queue=review#job"' in deck
    first, second = re.findall(r'href="/job/(\d+)\?queue=review', deck)[:2]
    page = client.get(f"/job/{first}?queue=review").text
    assert "← Review queue" in page and f'/job/{second}?queue=review#job' in page and "Next packet" in page
    last = client.get(f"/job/{second}?queue=review").text
    assert "last packet in the queue" in last
    assert "Review queue" not in client.get(f"/job/{first}").text


def test_skipping_from_the_queue_returns_to_the_queue_and_never_off_site(cfg, client):
    a, b = ready_job(cfg, 1), ready_job(cfg, 2)
    r = client.post(f"/job/{a}/skip", data={"reason": "too senior", "back": "/today/review"})
    assert r.status_code == 303 and r.headers["location"] == f"/today/review?undo={a}&did=skipped"   # with Undo
    r = client.post(f"/job/{b}/skip", data={"back": "https://evil.example/"})
    assert r.headers["location"] == f"/jobs?undo={b}&did=skipped"
    assert db.job(a)["status"] == "skipped" and db.job(a)["skip_reason"] == "too senior"


def test_navigation_names_current_page_and_skip_link(cfg, client):
    job_id = ready_job(cfg)
    html = client.get("/today").text
    assert '<a class="skiplink" href="#main">Skip to content</a>' in html and '<main id="main"' in html
    assert "&#34;" not in html.split("<main")[0]                         # the attribute is real, not escaped text
    top, tabs = html.split('<nav class="tabs"')[0], html.split('<nav class="tabs"')[1]
    assert top.count('aria-current="page"') == 1 and tabs.count('aria-current="page"') == 1
    assert re.search(r'aria-current="page"><svg[^>]*>.*?</svg><span>Today</span>', tabs, re.S)
    assert 'aria-current="page"' in client.get(f"/job/{job_id}").text.split('<nav class="tabs"')[1]
    css = (STATIC / "layout.css").read_text()
    middle = re.search(r"@media \(min-width: 641px\) and \(max-width: 900px\) \{(.*?)\n\}", css, re.S).group(1)
    assert "span" not in middle and ".ico { display: none; }" in middle       # labels stay, icons go


def test_times_say_seen_unless_the_board_gave_an_exact_posting_time(cfg, client):
    job_id = ready_job(cfg)
    page = client.get(f"/job/{job_id}").text
    assert "Seen just now" in page and "posted now ago" not in page.lower()
    db.update("jobs", job_id, {"posted_at": iso_in(hours=-5), "posted_precise": 1})
    assert "Posted 5h ago" in client.get(f"/job/{job_id}").text
    db.update("jobs", job_id, {"posted_precise": 0})
    assert "Seen just now" in client.get(f"/job/{job_id}").text
    for path in ("/", "/today", "/today/review", f"/job/{job_id}", f"/job/{job_id}/apply", "/pipeline", "/sources"):
        assert "now ago" not in client.get(path).text, path


def test_rows_say_when_pay_is_not_stated(cfg, client):
    ready_job(cfg)
    assert "pay not stated" in client.get("/today").text


def test_today_only_promises_a_phone_push_when_one_is_set_up(cfg, client):
    html = client.get("/today").text
    assert "Nothing to act on right now." in html and "phone" not in html.split("Nothing to act on")[1][:200]
    assert 'href="/jobs">See all jobs</a>' in html
    cfg["notify"]["ntfy"]["topic"] = "test-topic"
    assert "pushed to your phone" in client.get("/today").text


def test_a_role_approved_before_0_5_is_listed_as_needing_approval(cfg, client):
    job_id = ready_job(cfg)
    db.update("jobs", job_id, {"status": "approved", "approved_at": now_iso()})       # as a v0.4 database has it
    for path in ("/today", "/"):
        html = client.get(path).text
        assert "version 1 needs your approval" in html and f'href="/job/{job_id}#job"' in html, path
    approve(client, cfg, job_id)
    assert "open the apply kit" in client.get("/today").text
    db.update("jobs", job_id, {"status": "filled"})
    assert "prefill opened: check the form, then submit" in client.get("/today").text
    assert "form prefilled, submit it" not in client.get("/").text


def test_signing_in_with_no_destination_lands_on_today(cfg):
    cfg["dashboard"]["password"] = "s3cret"
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.post("/login", data={"password": "s3cret"}).headers["location"] == "/today"
    c2 = TestClient(make_app(cfg), follow_redirects=False)
    assert c2.post("/login", data={"password": "s3cret", "next": "/pipeline?status=applied"}).headers["location"] \
        == "/pipeline?status=applied"


def test_polling_code_never_reloads_over_typing_or_moves_focus():
    js = (STATIC / "app.js").read_text()
    assert "updatesBar(board" in js and "board.contains(document.activeElement)" in js
    assert "if (!busy()) { reload(); return; }" in js and "f.value !== f.defaultValue" in js
    assert "location.reload()" in js.split("const reload = ")[1].split(";")[1] or "location.reload();" in js
