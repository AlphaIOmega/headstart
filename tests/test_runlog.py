"""The Log page: the scanner's per-minute record, quiet stretches, the log-file reader, and the page itself."""
import asyncio
import os
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from headstart import db, runlog
from headstart.scanner import Scanner
from headstart.util import now, now_iso
from headstart.web.app import make_app


def _board(key="lever:acme", company="Acme", tier="hot", **over):
    source, board = key.split(":")
    db.insert("boards", {"key": key, "company": company, "source": source, "board": board, "tier": tier,
                         "last_try_at": now_iso(), "last_ok_at": now_iso(), "next_due_at": now_iso(), "active": 1, **over})


def test_rounds_in_one_minute_add_up_and_keep_board_names(cfg):
    at = now().replace(second=5)
    runlog.record_scan({"boards": 3, "ok": 2, "new": 4, "matched": 1, "pushed": 1, "seconds": 0.5},
                       failed={"lever:acme": "ReadTimeout"}, found={"ashby:beta": 4}, matched={"ashby:beta": 1}, at=at)
    runlog.record_scan({"boards": 2, "ok": 2, "new": 1, "matched": 0, "pushed": 0, "seconds": 0.25},
                       found={"ashby:beta": 1}, at=at.replace(second=40))
    (row,) = db.q("SELECT * FROM scan_minutes")
    assert (row["rounds"], row["checks"], row["ok"], row["failed"], row["found"], row["matched"], row["ms"]) == (2, 5, 4, 1, 5, 1, 750)
    assert row["extra"] == {"failed": {"lever:acme": "ReadTimeout"}, "found": {"ashby:beta": 5}, "matched": {"ashby:beta": 1}}


def test_the_scanner_records_each_round_and_which_board_failed(cfg, monkeypatch):
    _board("lever:acme", "Acme")
    _board("ashby:beta", "Beta")

    class Good:
        @staticmethod
        async def fetch_list(client, board, company, cfg):
            return []

    class Bad:
        @staticmethod
        async def fetch_list(client, board, company, cfg):
            raise TimeoutError("no answer")

    monkeypatch.setattr("headstart.scanner.sources.get", lambda name: Bad if name == "lever" else Good)
    monkeypatch.setattr("headstart.scanner.notify.system_alert", lambda *a, **k: None)
    round_ = asyncio.run(Scanner(cfg).scan(None, ["lever:acme", "ashby:beta"]))
    assert (round_["boards"], round_["ok"]) == (2, 1)
    (row,) = db.q("SELECT * FROM scan_minutes")
    assert (row["checks"], row["ok"], row["failed"]) == (2, 1, 1)
    assert list(row["extra"]["failed"]) == ["lever:acme"] and "no answer" in row["extra"]["failed"]["lever:acme"]


def test_quiet_stretches_are_found_and_a_restart_is_told_apart(cfg):
    for i in range(30):                       # 30 hot boards: about ten searches a minute, so 3 empty minutes is a gap
        _board(f"lever:b{i}", f"B{i}")
    base = now().replace(second=0, microsecond=0) - timedelta(minutes=60)
    for m in list(range(0, 10)) + list(range(25, 40)) + list(range(52, 61)):      # gaps: 10..24 and 40..51
        runlog.record_scan({"boards": 5, "ok": 5, "seconds": 0.1}, at=base + timedelta(minutes=m))
    rows = runlog.scan_rows(24)
    restart = (base + timedelta(minutes=25)).astimezone()
    gaps = runlog.quiet_stretches(rows, cfg, [restart])
    assert [(g["minutes"], g["restart"], g["ongoing"]) for g in gaps] == [(12, False, False), (15, True, False)]
    grid = runlog.day_grid(rows, gaps, runlog.recording_since(), {})
    states = [st for h in grid for st, _ in h["cells"]]
    assert states.count("quiet") == 27 and states.count("ok") == 34 and "idle" not in states
    health = runlog.health(cfg, runlog.boards(cfg), gaps, runlog.recording_since(), [], launchd=False)
    assert health["state"] == "warn" and health["searching"] == "ok"
    assert any(name == "Last 24 hours" and st == "warn" and "1 quiet stretch" in d for st, name, d in health["checks"])


def test_a_scanner_that_stopped_is_the_one_thing_that_reads_not_searching(cfg):
    _board(last_try_at=(now() - timedelta(minutes=30)).isoformat(timespec="seconds"),
           next_due_at=(now() - timedelta(minutes=27)).isoformat(timespec="seconds"))
    for i in range(30):
        _board(f"ashby:b{i}", f"B{i}", last_try_at=(now() - timedelta(minutes=31)).isoformat(timespec="seconds"),
               next_due_at=(now() - timedelta(minutes=28)).isoformat(timespec="seconds"))
    h = runlog.health(cfg, runlog.boards(cfg), [], None, [], launchd=False)
    assert h["state"] == "bad" and h["headline"] == "Not searching"
    assert ("warn", "Schedule") in [(st, name) for st, name, _ in h["checks"]]


def test_log_file_entries_get_dates_tracebacks_and_levels(cfg):
    f = cfg.data_dir / "headstart.log"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("\n".join([
        "23:50:00 INFO    headstart.daemon  Headstart running. Dashboard: http://127.0.0.1:8765",
        "00:10:00 WARNING headstart.scanner  lever:acme failed (1 in a row): ",
        "ERROR:    Exception in ASGI application",
        "Traceback (most recent call last):",
        '  File "/x/headstart/headstart/web/app.py", line 210, in inbox',
        "    return page(request)",
        "jinja2.exceptions.UndefinedError: 'x' is undefined",
        "11-13 10:20:24 INFO    headstart.scanner  watching 118 boards",
    ]) + "\n")
    end = datetime(2026, 11, 13, 10, 21).timestamp()
    os.utime(f, (end, end))
    e = runlog.read_log(cfg)["entries"]
    assert [x["at"].strftime("%m-%d %H:%M") for x in e] == ["11-12 23:50", "11-13 00:10", "11-13 00:10", "11-13 10:20"]
    assert e[2]["rank"] == 3 and e[2]["why"].endswith("'x' is undefined") and e[2]["where"] == "web/app.py line 210, in inbox"
    assert [p["level"] for p in runlog.problems(e, days=36500)] == ["bad", "warn"]
    assert len(runlog._starts(e)) == 1


def test_log_page_renders_empty_and_with_history(cfg):
    c = TestClient(make_app(cfg))
    r = c.get("/log")
    assert r.status_code == 200 and "The search history starts with the next board search" in r.text
    _board("ashby:beta", "Beta Co")
    runlog.record_scan({"boards": 1, "ok": 1, "new": 2, "matched": 1, "pushed": 1, "seconds": 0.2},
                       found={"ashby:beta": 2}, matched={"ashby:beta": 1})
    db.insert("notifications", {"ts": now_iso(), "kind": "found", "title": "Solutions Engineer · Beta Co", "message": "posted 2m ago",
                                "priority": 5, "delivered": 0, "error": "ntfy said 500"})
    page = c.get("/log").text
    for text in ("Just searched", "Beta Co", "1 matched your rules", "Push not delivered", "ntfy said 500", 'class="match"'):
        assert text in page, text
    live = c.get("/log/live")
    assert live.status_code == 200 and "lg-hero" in live.text and "<html" not in live.text
    assert "/log" in c.get("/more").text
