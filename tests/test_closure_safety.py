"""F: a posting is closed only on evidence. Partial pagination, changed search terms, a burst of scans after
sleep, a clock that jumped, a sudden drop in a board's size and failed reads cannot close a role; complete reads in
the same scope over real time can. Read health is reported per board, apart from whether roles are open."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from headstart import coverage, db, scanner
from headstart.sources import Listing, Posting, search_scope


def board(cfg, source="greenhouse", name="acme", **f):
    key = f"{source}:{name}"
    db.insert("boards", {"key": key, "company": "Acme", "source": source, "board": name, "tier": "normal",
                         "baseline_done": 1, **f})
    return db.q1("SELECT * FROM boards WHERE key=?", (key,))


def role(b, n, status="new"):
    p = Posting(source=b["source"], board=b["board"], native_id=str(n), company="Acme", title=f"Role {n}")
    jid = db.insert("jobs", {"uid": p.uid, "source": p.source, "board": p.board, "native_id": p.native_id,
                             "company": "Acme", "title": p.title, "status": status, "first_seen_at": "2026-12-01T00:00:00+00:00"})
    return jid, p.uid


@pytest.fixture()
def clock(monkeypatch):
    """Move Headstart's clock (scanner and util) to a chosen time."""
    state = {"t": datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)}

    def now_iso():
        return state["t"].isoformat(timespec="seconds")
    monkeypatch.setattr(scanner, "now_iso", now_iso)
    return state


def read(cfg, b, live, listing=None, clock=None, hours=0):
    if clock is not None:
        clock["t"] += timedelta(hours=hours)
    postings = listing if listing is not None else Listing([object()] * max(1, len(live)))
    why = scanner.track_closures(cfg, db.q1("SELECT * FROM boards WHERE key=?", (b["key"],)), set(live), postings)
    db.x("UPDATE boards SET last_count=? WHERE key=?", (len(postings) or db.q1("SELECT last_count FROM boards WHERE key=?", (b["key"],))["last_count"], b["key"]))
    return why


def test_complete_reads_over_a_day_close_a_role(cfg, clock):
    b = board(cfg, last_count=2)
    gone, _ = role(b, 1)
    kept, uid = role(b, 2)
    for h in (0, 1, 2):
        read(cfg, b, {uid}, clock=clock, hours=h and 1)
    assert db.job(gone)["status"] == "new" and db.job(gone)["miss_count"] == 3   # three misses, two hours: not yet
    read(cfg, b, {uid}, clock=clock, hours=23)
    assert db.job(gone)["status"] == "closed" and db.job(kept)["status"] == "new"


def test_a_burst_of_scans_after_sleep_or_a_clock_jump_cannot_close(cfg, clock):
    b = board(cfg, last_count=2)
    gone, _ = role(b, 1)
    _, uid = role(b, 2)
    for _ in range(10):                                     # ten scans in the minutes after the computer wakes
        read(cfg, b, {uid}, clock=clock, hours=0.01)
    assert db.job(gone)["status"] == "new"
    read(cfg, b, {uid}, clock=clock, hours=-48)            # the clock went backwards
    assert db.job(gone)["status"] == "new"


def test_partial_pagination_counts_no_misses(cfg, clock):
    b = board(cfg, source="workday", name="acme.wd5.myworkdayjobs.com|acme|Ext", last_count=2)
    gone, _ = role(b, 1)
    _, uid = role(b, 2)
    scope = search_scope(["solutions engineer"])
    read(cfg, b, {uid, "x"}, listing=Listing([1, 2], complete=True, scope=scope), clock=clock)   # both seen in scope
    db.x("UPDATE jobs SET seen_scope=? WHERE id=?", (scope, gone))
    for _ in range(5):
        assert read(cfg, b, {uid}, listing=Listing([1, 2], complete=False, scope=scope), clock=clock, hours=12) == "partial"
    assert db.job(gone)["status"] == "new" and (db.job(gone)["miss_count"] or 0) == 0


def test_changed_search_terms_say_nothing_about_roles_found_under_the_old_ones(cfg, clock):
    b = board(cfg, source="workday", name="acme.wd5.myworkdayjobs.com|acme|Ext", last_count=2)
    gone, _ = role(b, 1)
    old, new = search_scope(["solutions engineer"]), search_scope(["sales engineer"])
    db.x("UPDATE jobs SET seen_scope=? WHERE id=?", (old, gone))
    for _ in range(5):
        read(cfg, b, {"other"}, listing=Listing([1, 2], complete=True, scope=new), clock=clock, hours=12)
    assert db.job(gone)["status"] == "new" and (db.job(gone)["miss_count"] or 0) == 0
    for _ in range(4):                                      # the same search, complete, over a day: now it closes
        read(cfg, b, {"other"}, listing=Listing([1, 2], complete=True, scope=old), clock=clock, hours=12)
    assert db.job(gone)["status"] == "closed"
    assert search_scope(["Sales Engineer", "x"]) == search_scope(["x", "sales engineer "])


def test_an_empty_answer_or_a_sudden_drop_is_a_glitch(cfg, clock):
    b = board(cfg, last_count=40)
    jobs = [role(b, n) for n in range(40)]
    for _ in range(5):
        assert read(cfg, b, set(), listing=Listing([]), clock=clock, hours=12) == "empty"
    half = {uid for _, uid in jobs[:15]}
    for _ in range(6):                                      # three days at half size: a glitch until then
        assert read(cfg, b, half, listing=Listing([1] * 15), clock=clock, hours=12) == "drop"
    assert db.scalar("SELECT COUNT(*) FROM jobs WHERE status='closed'") == 0
    assert read(cfg, b, half, listing=Listing([1] * 15), clock=clock, hours=12) == ""   # now believed
    for _ in range(3):
        read(cfg, b, half, listing=Listing([1] * 15), clock=clock, hours=12)
    assert db.scalar("SELECT COUNT(*) FROM jobs WHERE status='closed'") == 25


def test_an_applied_role_keeps_its_application_when_the_posting_goes(cfg, clock):
    b = board(cfg, last_count=1)
    jid, _ = role(b, 1, status="applied")
    for h in (0, 12, 12, 12):
        read(cfg, b, {"other"}, clock=clock, hours=h)
    j = db.job(jid)
    assert j["status"] == "applied" and j["posting_closed_at"]


def test_a_failed_read_backs_off_respects_retry_after_and_counts_no_misses(cfg, monkeypatch):
    import asyncio
    asyncio.run(_failed_read(cfg, monkeypatch))


async def _failed_read(cfg, monkeypatch):
    b = board(cfg, last_count=1, last_ok_at=datetime.now(timezone.utc).isoformat())
    jid, _ = role(b, 1)
    resp = httpx.Response(429, headers={"retry-after": "7200"}, request=httpx.Request("GET", "https://x"))

    class Down:
        async def fetch_list(self, *a):
            raise httpx.HTTPStatusError("429", request=resp.request, response=resp)
    monkeypatch.setattr(scanner.sources, "get", lambda s: Down())
    sc = scanner.Scanner(cfg)
    import asyncio
    async with httpx.AsyncClient() as client:
        await sc._scan_board(client, b["key"], asyncio.Semaphore(1))
    row = db.q1("SELECT * FROM boards WHERE key=?", (b["key"],))
    due = datetime.fromisoformat(row["next_due_at"])
    assert due - datetime.now(due.tzinfo) > timedelta(minutes=90)      # at least what the board asked for (×0.8)
    assert (db.job(jid)["miss_count"] or 0) == 0
    assert coverage.health(row | {"failures": 3}, cfg)["state"] == "failing"


def test_read_health_is_separate_and_every_board_can_be_opened_by_hand(cfg):
    now = datetime.now(timezone.utc)
    ok = board(cfg, name="a", last_ok_at=now.isoformat(), coverage="complete")
    srch = board(cfg, source="workday", name="h.wd1.myworkdayjobs.com|t|Ext", last_ok_at=now.isoformat(), coverage="search")
    part = board(cfg, source="smartrecruiters", name="Acme", last_ok_at=now.isoformat(), coverage="partial",
                 coverage_note="stopped at 1,000 postings")
    stale = board(cfg, name="b", last_ok_at=(now - timedelta(days=2)).isoformat(), coverage="complete")
    states = [coverage.health(x, cfg)["state"] for x in (ok, srch, part, stale)]
    assert states == ["ok", "search", "partial", "stale"]
    assert coverage.health(part, cfg)["text"].startswith("stopped at 1,000 postings")
    assert coverage.health(srch, cfg)["review_url"] == "https://h.wd1.myworkdayjobs.com/Ext"
    assert coverage.public_url("page", "js|https://acme.com/jobs?q={q}") == "https://acme.com/jobs?q="
    s = coverage.summary(cfg)
    assert (s["boards"], s["readable"], s["attention"]) == (4, 3, 1)


def test_sources_page_shows_coverage_and_a_manual_route(cfg):
    from fastapi.testclient import TestClient
    from headstart.web.app import make_app
    board(cfg, name="z", failures=4, last_error="HTTPStatusError: 500")
    html = TestClient(make_app(cfg)).get("/sources").text
    assert "Coverage: 0 of 1 boards" in html and "Cannot read it now" in html
    assert 'href="https://job-boards.greenhouse.io/z"' in html and "Open the board yourself" in html
