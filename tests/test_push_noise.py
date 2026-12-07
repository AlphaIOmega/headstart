"""Pushes that were noise on 2026-11-13: a role pushed twice in one second, and one
"board failed 8 scans" alert per Workday board while Workday's data centres were down."""
import asyncio
from datetime import timedelta

import httpx

from headstart import db, notify
from headstart.scanner import Scanner
from headstart.util import now, now_iso

from conftest import pushes


def _board(key, company, last_ok=None, failures=0):
    source, board = key.split(":", 1)
    db.insert("boards", {"key": key, "company": company, "source": source, "board": board, "tier": "hot",
                         "last_try_at": now_iso(), "last_ok_at": last_ok, "next_due_at": now_iso(),
                         "active": 1, "failures": failures})


def _521(url="https://zoom.wd5.myworkdayjobs.com/wday/cxs/zoom/Zoom/jobs"):
    req = httpx.Request("POST", url)
    return httpx.HTTPStatusError("Server error '521 <none>'", request=req, response=httpx.Response(521, request=req))


def _scan_with(cfg, monkeypatch, exc, keys):
    class Down:
        @staticmethod
        async def fetch_list(client, board, company, cfg):
            raise exc
    monkeypatch.setattr("headstart.scanner.sources.get", lambda name: Down)
    asyncio.run(Scanner(cfg).scan(None, keys))


def _topic(cfg, monkeypatch):
    cfg["notify"]["ntfy"]["topic"] = "test-topic"
    monkeypatch.setattr(notify.httpx, "post", lambda *a, **k: httpx.Response(200, request=httpx.Request("POST", "x")))


def test_a_role_is_pushed_once_however_many_paths_ask(cfg, monkeypatch):
    _topic(cfg, monkeypatch)
    jid = db.insert("jobs", {"uid": "workday:sps|1", "source": "workday", "board": "sps", "company": "SPS Commerce",
                             "title": "Business Solution Architect", "status": "new", "tier": "core",
                             "first_seen_at": now_iso()})
    stale = db.job(jid)
    assert notify.job_found(stale, cfg) is True
    assert notify.job_found(stale, cfg, note="not scored yet; location unclear") is False   # the stale copy
    assert len(pushes("found")) == 1
    assert db.job(jid)["notified_at"]


def test_a_platform_outage_sends_no_per_board_alert_before_a_day(cfg, monkeypatch):
    _topic(cfg, monkeypatch)
    six_h = (now() - timedelta(hours=6)).isoformat(timespec="seconds")
    keys = [f"workday:{n}.wd5|{n}|{n}" for n in ("zoom", "logitech", "zendesk")]
    for k in keys:
        _board(k, k.split("|")[1].title(), last_ok=six_h, failures=7)   # the next failure is the 8th
    _scan_with(cfg, monkeypatch, _521(), keys)
    assert pushes("alert") == []
    assert all(b["failures"] == 8 for b in db.q("SELECT failures FROM boards"))


def test_a_day_long_outage_is_one_grouped_alert(cfg, monkeypatch):
    _topic(cfg, monkeypatch)
    day = (now() - timedelta(hours=26)).isoformat(timespec="seconds")
    keys = [f"workday:{n}.wd5|{n}|{n}" for n in ("zoom", "logitech", "zendesk")]
    for k in keys:
        _board(k, k.split("|")[1].title(), last_ok=day, failures=20)
    _board("workday:sps.wd108|sps|SPS", "SPS Commerce", last_ok=now_iso())
    _scan_with(cfg, monkeypatch, _521(), keys)
    _scan_with(cfg, monkeypatch, httpx.ConnectTimeout("no answer"), keys)       # a later round: still one
    (alert,) = pushes("alert")
    assert "Workday" in alert["message"] and "3 of 4" in alert["message"]
    assert "Logitech" in alert["message"] and "Zoom" in alert["message"]


def test_a_board_that_moved_still_alerts_at_eight(cfg, monkeypatch):
    _topic(cfg, monkeypatch)
    _board("lever:acme", "Acme", last_ok=now_iso(), failures=7)
    req = httpx.Request("GET", "https://api.lever.co/v0/postings/acme")
    _scan_with(cfg, monkeypatch, httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req)),
               ["lever:acme"])
    (alert,) = pushes("alert")
    assert "Acme's job board has failed 8 scans in a row" in alert["message"]


def test_workday_maintenance_redirect_counts_as_an_outage_not_a_moved_board(cfg, monkeypatch):
    """2026-11-14: after the 521s, Workday redirected every request to its static maintenance page. Followed,
    that was a 200 HTML page and a JSONDecodeError, so each board alerted at 8 as if it had moved."""
    from headstart.sources import BoardDown, workday

    def handler(request):
        if request.url.host == "static.community.workday.com":
            return httpx.Response(200, text="<title>Workday is currently unavailable.</title>",
                                  headers={"content-type": "text/html"})
        return httpx.Response(303, headers={"location": "https://static.community.workday.com/maintenance-page.html"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            return await workday.fetch_list(c, "zoom.wd5.myworkdayjobs.com|zoom|Zoom", "Zoom", cfg)
    try:
        asyncio.run(go())
        raise AssertionError("expected BoardDown")
    except BoardDown:
        pass

    _topic(cfg, monkeypatch)
    _board("workday:zoom.wd5|zoom|Zoom", "Zoom", last_ok=(now() - timedelta(hours=6)).isoformat(timespec="seconds"),
           failures=7)
    _scan_with(cfg, monkeypatch, BoardDown("Workday is down for maintenance"), ["workday:zoom.wd5|zoom|Zoom"])
    assert pushes("alert") == []


def test_workday_html_without_a_redirect_is_still_recognised(cfg):
    from headstart.sources import BoardDown, workday

    def handler(request):
        return httpx.Response(200, text="<html>Workday is currently unavailable.</html>",
                              headers={"content-type": "text/html"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await workday.fetch_list(c, "zoom.wd5.myworkdayjobs.com|zoom|Zoom", "Zoom", cfg)
    try:
        asyncio.run(go())
        raise AssertionError("expected BoardDown")
    except BoardDown:
        pass


def test_one_alert_when_many_threads_hit_the_same_problem_at_once(cfg, monkeypatch):
    """The outage test above failed about one run in four: each failing board decides in its own thread,
    and the cooldown was read, then written, so two threads could both see "not sent yet"."""
    import threading
    _topic(cfg, monkeypatch)
    go = threading.Barrier(12)

    def fire():
        go.wait()
        notify.system_alert(cfg, "Workday is down", "outage:workday", 24)

    threads = [threading.Thread(target=fire) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(pushes("alert")) == 1
