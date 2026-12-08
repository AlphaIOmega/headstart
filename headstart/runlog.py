"""What the Log page shows. One durable row per minute says when boards were searched (the scanner
writes it); the readers below put that next to what the database already keeps (each board's last
and next search, role events, pushes, AI calls, failed tasks) and the daemon's own log file.

Nothing here decides anything about a role: it is a window, not a rule."""
from __future__ import annotations

import logging
import math
import re
import time
from datetime import date, datetime, time as dtime, timedelta

from . import db, notify, timefmt
from .config import Config
from .util import UTC, clip, dumps, humanize_minutes, now, parse_dt

log = logging.getLogger(__name__)

MINUTE = "%Y-%m-%dT%H:%M"


# ---- writing: the scanner's record ---------------------------------------------------------------

def record_scan(round_: dict, failed: dict | None = None, found: dict | None = None,
                matched: dict | None = None, at: datetime | None = None) -> None:
    """Add one scan round to its minute. `failed` is {board key: error}; `found` and `matched` are
    {board key: count} for boards that listed new postings or roles that passed the rules."""
    minute = (at or now()).strftime(MINUTE)
    checks, ok = int(round_.get("boards") or 0), int(round_.get("ok") or 0)
    with db._write_lock:
        db.x("INSERT INTO scan_minutes (minute, rounds, checks, ok, failed, found, matched, pushed, ms) "
             "VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(minute) DO UPDATE SET rounds=rounds+1, "
             "checks=checks+excluded.checks, ok=ok+excluded.ok, failed=failed+excluded.failed, "
             "found=found+excluded.found, matched=matched+excluded.matched, pushed=pushed+excluded.pushed, "
             "ms=ms+excluded.ms",
             (minute, checks, ok, max(checks - ok, 0), int(round_.get("new") or 0), int(round_.get("matched") or 0),
              int(round_.get("pushed") or 0), int(float(round_.get("seconds") or 0) * 1000)))
        if failed or found or matched:
            extra = (db.q1("SELECT extra FROM scan_minutes WHERE minute=?", (minute,)) or {}).get("extra") or {}
            if failed:
                extra.setdefault("failed", {}).update(failed)
            for name, add in (("found", found), ("matched", matched)):
                for key, n in (add or {}).items():
                    extra.setdefault(name, {})[key] = extra.get(name, {}).get(key, 0) + n
            db.x("UPDATE scan_minutes SET extra=? WHERE minute=?", (dumps(extra), minute))


def prune(cfg: Config) -> int:
    days = float(cfg["ops"].get("scan_log_days", 30) or 30)
    return db.x("DELETE FROM scan_minutes WHERE minute<?", ((now() - timedelta(days=days)).strftime(MINUTE),))


# ---- small helpers -------------------------------------------------------------------------------

def _local(ts) -> datetime | None:
    d = parse_dt(ts)
    return d.astimezone() if d else None


def _minute_dt(minute: str) -> datetime:
    return datetime.strptime(minute, MINUTE).replace(tzinfo=UTC)


def stamp(ts, seconds: bool = True) -> str:
    """A timestamp in this computer's own time: the time alone for today, with the date otherwise."""
    d = ts if isinstance(ts, datetime) else _local(ts)
    if not d:
        return "–"
    d = d.astimezone()
    t = timefmt.clock(d, seconds)
    return t if d.date() == datetime.now().astimezone().date() else timefmt.month_day(d) + ", " + t


def span(seconds: float | None) -> str:
    if seconds is None:
        return "–"
    s = max(0, int(seconds))
    if s < 90:
        return f"{s} s"
    if s < 90 * 60:
        return f"{s // 60} min"
    if s < 48 * 3600:
        return f"{s // 3600} h {s % 3600 // 60} min" if s % 3600 >= 60 else f"{s // 3600} h"
    return f"{s // 86400} d"


def _secs_since(ts) -> float | None:
    d = parse_dt(ts)
    return (now() - d).total_seconds() if d else None


def _plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else (many or word + 's')}"


def board_names() -> dict[str, str]:
    return {b["key"]: b["company"] or b["key"] for b in db.q("SELECT key, company FROM boards")}


def expected_per_minute(cfg: Config) -> float:
    """Board searches per minute the schedule calls for."""
    iv = cfg["scan"]["intervals_minutes"]
    rows = db.q("SELECT tier, COUNT(*) n FROM boards WHERE active=1 GROUP BY tier")
    return sum(r["n"] / float(iv.get(r["tier"] or "normal", iv.get("normal", 8))) for r in rows)


def quiet_after(cfg: Config) -> int:
    """Minutes with no search at all before it counts as a quiet stretch. With many boards something is
    due every few seconds, so three empty minutes already mean the scanner was not turning."""
    rate = expected_per_minute(cfg)
    if rate <= 0:
        return 60
    return 3 if rate >= 2 else max(3, math.ceil(6 / rate))


# ---- the daemon's log file -----------------------------------------------------------------------

LINE = re.compile(r"^(?:(\d\d)-(\d\d) )?(\d\d):(\d\d):(\d\d) (DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(\S+)\s+(.*)$")
BARE = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL):\s+(.*)$")       # uvicorn's own lines carry no time
FRAME = re.compile(r'File ".*?/headstart/headstart/([^"]+)", line (\d+), in (\S+)')
RANK = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 3}


def read_log(cfg: Config, max_bytes: int = 600_000) -> dict:
    """The end of data/headstart.log as entries (a traceback stays with the line that raised it), each with
    its time worked out. Older lines were written without a date: walking back from the file's last
    write, the date steps back each time the clock jumps forward."""
    f = cfg.data_dir / "headstart.log"
    out = {"path": str(f), "size": 0, "cut": False, "entries": []}
    if not f.exists():
        return out
    st = f.stat()
    out["size"] = st.st_size
    with open(f, "rb") as fh:
        if st.st_size > max_bytes:
            fh.seek(st.st_size - max_bytes)
            fh.readline()
            out["cut"] = True
        text = fh.read().decode("utf-8", "replace")
    entries: list[dict] = []
    for line in text.splitlines():
        m = LINE.match(line)
        if m:
            entries.append({"md": (int(m[1]), int(m[2])) if m[1] else None, "hms": (int(m[3]), int(m[4]), int(m[5])),
                            "level": m[6], "logger": m[7].replace("headstart.", ""), "msg": m[8], "more": []})
            continue
        b = BARE.match(line)
        if b:
            entries.append({"md": None, "hms": None, "level": b[1], "logger": "dashboard", "msg": b[2], "more": []})
        elif entries and line.strip():
            entries[-1]["more"].append(line)
    end = datetime.fromtimestamp(st.st_mtime)
    day, later = end.date(), None
    for e in reversed(entries):
        if e["hms"] is None:
            continue
        t = dtime(*e["hms"])
        if e["md"]:
            try:
                cand = date(end.year, *e["md"])
                day = cand if cand <= end.date() + timedelta(days=1) else date(end.year - 1, *e["md"])
            except ValueError:
                pass
        elif later is not None and t > later:
            day -= timedelta(days=1)
        later = t
        e["at"] = datetime.combine(day, t).astimezone()
    last = None
    for e in entries:
        if e.get("at"):
            last = e["at"]
        else:
            e["at"] = last
        e["rank"] = RANK.get(e["level"], 1)
        if any(x.startswith("Traceback") for x in e["more"]):
            frames = [m for m in (FRAME.search(x) for x in e["more"]) if m]
            e["why"] = e["more"][-1].strip()        # the exception itself is the traceback's last line
            e["where"] = f"{frames[-1][1]} line {frames[-1][2]}, in {frames[-1][3]}" if frames else ""
            e["rank"] = 3
    out["entries"] = entries
    return out


def _starts(entries: list[dict]) -> list[datetime]:
    return [e["at"] for e in entries if e["logger"] == "daemon" and e["msg"].startswith("Headstart running") and e.get("at")]


# ---- searches ------------------------------------------------------------------------------------

def scan_rows(hours: float = 24) -> list[dict]:
    since = (now() - timedelta(hours=hours)).strftime(MINUTE)
    rows = db.q("SELECT * FROM scan_minutes WHERE minute>=? ORDER BY minute", (since,))
    for r in rows:
        r["at"] = _minute_dt(r["minute"]).astimezone()
        r["extra"] = r.get("extra") or {}
    return rows


def recording_since() -> datetime | None:
    first = db.scalar("SELECT MIN(minute) FROM scan_minutes")
    return _minute_dt(first).astimezone() if first else None


def quiet_stretches(rows: list[dict], cfg: Config, starts: list[datetime] | None = None) -> list[dict]:
    """Runs of minutes in which no board was searched, newest first. One that ends at a daemon start
    is a restart; the last one may still be going."""
    limit, out = quiet_after(cfg), []
    nowl = datetime.now().astimezone()
    times = [r["at"] for r in rows]
    for a, b in zip(times, times[1:] + [None]):
        end = b or nowl
        quiet = int((end - a).total_seconds() // 60) - 1
        if quiet < limit:
            continue
        frm = a + timedelta(minutes=1)
        restart = any(frm - timedelta(minutes=2) <= s <= end + timedelta(minutes=2) for s in starts or [])
        out.append({"from": frm, "to": end, "minutes": quiet, "ongoing": b is None, "restart": restart})
    return out[::-1]


def _tip(r: dict, names: dict) -> str:
    bits = [timefmt.clock(r["at"]), _plural(r["checks"], "search", "searches")]
    if r["found"]:
        bits.append(_plural(r["found"], "new posting"))
    if r["matched"]:
        bits.append(_plural(r["matched"], "role") + " for you: " + ", ".join(names.get(k, k) for k in r["extra"].get("matched", {})))
    if r["failed"]:
        bits.append("no answer from " + ", ".join(names.get(k, k) for k in r["extra"].get("failed", {})) if r["extra"].get("failed")
                    else _plural(r["failed"], "board") + " did not answer")
    return " · ".join(bits)


def day_grid(rows: list[dict], gaps: list[dict], since: datetime | None, names: dict) -> list[dict]:
    """24 rows of 60 minutes, newest hour first. A cell is ok / match / fail when boards were searched that
    minute, quiet inside a quiet stretch, idle for a lone empty minute, none before recording began."""
    by = {r["at"].replace(second=0, microsecond=0): r for r in rows}
    nowl = datetime.now().astimezone().replace(second=0, microsecond=0)
    top, hours = nowl.replace(minute=0), []
    for h in range(24):
        start, cells, total = top - timedelta(hours=h), [], 0
        for m in range(60):
            t = start + timedelta(minutes=m)
            r = by.get(t)
            if t > nowl:
                cells.append(("future", ""))
            elif r:
                total += r["checks"]
                cells.append(("fail" if r["failed"] else "match" if r["matched"] else "ok", _tip(r, names)))
            elif since is None or t < since.replace(second=0, microsecond=0):
                cells.append(("none", ""))
            elif any(g["from"] <= t < g["to"] for g in gaps):
                cells.append(("quiet", timefmt.clock(t) + " · nothing searched"))
            else:
                cells.append(("idle", timefmt.clock(t) + " · nothing due"))
        hours.append({"label": timefmt.hour(start).lower(), "cells": cells, "checks": total})
    while len(hours) > 6 and all(st in ("none", "future") for st, _ in hours[-1]["cells"]):
        hours.pop()             # hours from before the log began: the grid grows to 24 rows as history builds
    return hours


def by_hour(rows: list[dict]) -> list[dict]:
    out: dict = {}
    for r in rows:
        k = r["at"].replace(minute=0, second=0, microsecond=0)
        h = out.setdefault(k, {"at": k, "minutes": 0, "checks": 0, "failed": 0, "found": 0, "matched": 0, "pushed": 0})
        h["minutes"] += 1
        for c in ("checks", "failed", "found", "matched", "pushed"):
            h[c] += r[c] or 0
    hours = sorted(out.values(), key=lambda h: h["at"], reverse=True)
    top = max((h["checks"] for h in hours), default=0) or 1
    for h in hours:
        h["pct"] = round(100 * h["checks"] / top)
        h["label"] = stamp(h["at"], seconds=False).replace(":00", "")
    return hours


def by_day(cfg: Config) -> list[dict]:
    days = float(cfg["ops"].get("scan_log_days", 30) or 30)
    rows = db.q("SELECT substr(minute, 1, 13) h, COUNT(*) minutes, SUM(checks) checks, SUM(failed) failed, "
                "SUM(found) found, SUM(matched) matched, SUM(pushed) pushed FROM scan_minutes WHERE minute>=? GROUP BY h",
                ((now() - timedelta(days=days)).strftime(MINUTE),))
    out: dict = {}
    for r in rows:
        d = datetime.strptime(r["h"], "%Y-%m-%dT%H").replace(tzinfo=UTC).astimezone().date()
        o = out.setdefault(d, {"day": d, "minutes": 0, "checks": 0, "failed": 0, "found": 0, "matched": 0, "pushed": 0})
        for c in ("minutes", "checks", "failed", "found", "matched", "pushed"):
            o[c] += r[c] or 0
    today, since = datetime.now().astimezone(), recording_since()
    for d, o in out.items():
        start = datetime.combine(d, dtime.min).astimezone()
        begin = max(start, since) if since else start
        end = min(start + timedelta(days=1), today)
        possible = max(1, int((end - begin).total_seconds() // 60))
        o["up"] = min(100, round(100 * o["minutes"] / possible))
        o["label"] = "Today" if d == today.date() else timefmt.weekday_month_day(d)
    return sorted(out.values(), key=lambda o: o["day"], reverse=True)


def minute_list(rows: list[dict], names: dict, limit: int = 180) -> list[dict]:
    out = []
    for r in rows[::-1][:limit]:
        ex = r["extra"]
        out.append({"time": timefmt.clock(r["at"]), "day": r["at"].date(), "rounds": r["rounds"], "checks": r["checks"],
                    "found": r["found"], "matched": r["matched"], "failed": r["failed"], "pushed": r["pushed"],
                    "ms": r["ms"],
                    "matched_names": [names.get(k, k) for k in ex.get("matched", {})],
                    "found_names": [names.get(k, k) for k in ex.get("found", {})],
                    "errors": [(names.get(k, k), v) for k, v in ex.get("failed", {}).items()]})
    return out


# ---- boards --------------------------------------------------------------------------------------

def boards(cfg: Config) -> list[dict]:
    iv = cfg["scan"]["intervals_minutes"]
    out = []
    for b in db.q("SELECT * FROM boards WHERE active=1"):
        every = float(iv.get(b["tier"] or "normal", iv.get("normal", 8)))
        due = parse_dt(b["next_due_at"])
        in_s = (due - now()).total_seconds() if due else None
        if b["failures"]:
            state = "failing" if b["failures"] >= 3 else "retrying"
        elif not b["last_try_at"]:
            state = "new"
        elif in_s is not None and in_s < -120:
            state = "overdue"
        else:
            state = "ok"
        out.append({**b, "every": every, "in_s": in_s, "state": state, "ago_s": _secs_since(b["last_try_at"]),
                    "last": stamp(b["last_try_at"]) if b["last_try_at"] else "not yet",
                    "next": "–" if in_s is None else ("due now" if -120 <= in_s <= 0 else
                                                      f"{span(-in_s)} late" if in_s < 0 else f"in {span(in_s)}")})
    order = {"failing": 0, "overdue": 1, "retrying": 2, "new": 3, "ok": 4}
    return sorted(out, key=lambda b: (order[b["state"]], b["ago_s"] if b["ago_s"] is not None else 1e12))


# ---- activity ------------------------------------------------------------------------------------

# "sent" means ntfy accepted the message; whether the phone showed it is not something Headstart can see.
PUSH_TEXT = {"sent": "Push accepted by ntfy", "queued": "Push queued", "retrying": "Push retrying",
             "failed": "Push failed", "disabled": "Push not sent (phone notifications off)"}

EVENT_TEXT = {
    "discovered": "Found a matching role", "scored": "Scored", "pushed": "Pushed to your phone", "drafted": "Drafted the packet",
    "verified": "Checked the facts", "rendered": "Built the files", "prefilled": "Prefill session",
    "prefill_blocked": "Prefill stopped before typing", "prefill_nothing": "Prefill filled nothing",
    "prefill_refused": "Prefill refused", "prefill_error": "Prefill could not run",
    "confirmation_suggested": "Site appeared to confirm (yours to confirm)", "answers_used": "You recorded answers used",
    "recovered": "Picked up again after a restart", "confirmed": "You confirmed a line", "confirmed_applied": "You confirmed you submitted", "answers_drafted": "Drafted form answers",
    "rebucketed": "Re-sorted", "posting_closed": "Posting taken down", "error": "Step failed",
    "status:filtered": "Filtered out", "status:low_fit": "Marked low fit", "status:ready": "Packet ready",
    "status:approved": "You approved it", "status:filled": "Prefill opened", "status:applied": "Applied",
    "status:skipped": "Skipped", "status:closed": "Closed", "status:new": "Back in the queue",
}


def activity(log_entries: list[dict], days: float = 7, limit: int = 400) -> list[dict]:
    """One newest-first list of what Headstart did: role steps, pushes, AI calls, and its own starts and stops."""
    since = (now() - timedelta(days=days)).isoformat(timespec="seconds")
    items = []
    for e in db.q("SELECT e.ts, e.kind, e.detail, e.job_id, j.company, j.title FROM events e LEFT JOIN jobs j ON j.id=e.job_id "
                  "WHERE e.ts>=? ORDER BY e.id DESC LIMIT ?", (since, limit)):
        who = " · ".join(x for x in (e["title"], e["company"]) if x)
        items.append({"at": _local(e["ts"]), "group": "roles", "bad": e["kind"] == "error",
                      "text": EVENT_TEXT.get(e["kind"], e["kind"].replace("status:", "status ").replace("_", " ").capitalize()),
                      "sub": " — ".join(x for x in (who, clip(e["detail"] or "", 140)) if x),
                      "href": f"/job/{e['job_id']}" if e["job_id"] else ""})
    for n in db.q("SELECT * FROM notifications WHERE ts>=? ORDER BY id DESC LIMIT ?", (since, limit)):
        state = n.get("state") or ("sent" if n["delivered"] else "failed")      # rows from before the outbox
        items.append({"at": _local(n["ts"]), "group": "push", "bad": state in ("failed", "disabled"),
                      "text": PUSH_TEXT.get(state, "Push") + f" ({n['kind'] or 'note'})",
                      "sub": " — ".join(x for x in (n["title"], clip((n["error"] if not n["delivered"] else n["message"]) or "", 140)) if x),
                      "href": f"/job/{n['job_id']}" if n["job_id"] else ""})
    for c in db.q("SELECT c.*, j.company, j.title FROM llm_calls c LEFT JOIN jobs j ON j.id=c.job_id WHERE c.ts>=? "
                  "ORDER BY c.id DESC LIMIT ?", (since, limit)):
        who = " · ".join(x for x in (c["title"], c["company"]) if x)
        took = f"{(c['duration_ms'] or 0) / 1000:.1f} s"
        items.append({"at": _local(c["ts"]), "group": "ai", "bad": not c["ok"],
                      "text": f"AI {c['purpose']}" + ("" if c["ok"] else " failed"),
                      "sub": " — ".join(x for x in (who, f"{c['model']}, {took}", clip(c["error"] or "", 140) if not c["ok"] else "") if x),
                      "href": f"/job/{c['job_id']}" if c["job_id"] else ""})
    cutoff = datetime.now().astimezone() - timedelta(days=days)
    for e in log_entries:
        if not e.get("at") or e["at"] < cutoff or e["logger"] != "daemon":
            continue
        if e["msg"].startswith("Headstart running"):
            items.append({"at": e["at"], "group": "system", "bad": False, "text": "Headstart started", "sub": "", "href": ""})
        elif e["msg"] == "stopped":
            items.append({"at": e["at"], "group": "system", "bad": False, "text": "Headstart stopped", "sub": "", "href": ""})
    for name in ("backup", "tiers", "dead_boards", "ghosts", "weekly"):
        ts = db.kv_get(f"periodic:{name}")
        if ts and ts >= since:
            items.append({"at": _local(ts), "group": "system", "bad": False, "sub": "", "href": "",
                          "text": {"backup": "Nightly backup", "tiers": "Board schedule review", "dead_boards": "Dead-board check",
                                   "ghosts": "Ghosted-application check", "weekly": "Weekly report"}[name]})
    items = [i for i in items if i["at"]]
    items.sort(key=lambda i: i["at"], reverse=True)
    for i in items[:limit]:
        i["when"] = stamp(i["at"])
    return items[:limit]


# ---- problems ------------------------------------------------------------------------------------

def problems(log_entries: list[dict], days: float = 7) -> list[dict]:
    """Warnings and errors from the log file, plus failures only the database knows about."""
    cutoff = datetime.now().astimezone() - timedelta(days=days)
    since = (now() - timedelta(days=days)).isoformat(timespec="seconds")
    out = []
    for e in log_entries:
        if e["rank"] < 2 or (e.get("at") and e["at"] < cutoff):
            continue
        out.append({"at": e.get("at"), "level": "bad" if e["rank"] >= 3 else "warn", "source": e["logger"],
                    "text": e["msg"] or e.get("why", ""), "why": e.get("why", ""), "where": e.get("where", ""),
                    "trace": "\n".join(e["more"]) if e["more"] else ""})
    logged = [(p["at"], p["text"]) for p in out if p["at"]]

    def in_log(at, text) -> bool:
        probe = (text or "")[:40]
        return bool(probe) and any(probe in t and abs((a - at).total_seconds()) < 180 for a, t in logged)

    for c in db.q("SELECT c.*, j.company FROM llm_calls c LEFT JOIN jobs j ON j.id=c.job_id WHERE c.ok=0 AND c.ts>=?", (since,)):
        at = _local(c["ts"])
        if not in_log(at, c["error"]):
            out.append({"at": at, "level": "warn", "source": "AI call", "why": "", "where": "", "trace": "",
                        "text": f"{c['purpose']} ({c['model']})" + (f" for {c['company']}" if c["company"] else "") + f": {c['error'] or 'failed'}"})
    for n in db.q("SELECT * FROM notifications WHERE delivered=0 AND COALESCE(state,'failed') IN ('failed','disabled') "
                  "AND ts>=?", (since,)):
        out.append({"at": _local(n["ts"]), "level": "bad", "source": "push", "why": "", "where": "", "trace": "",
                    "text": f"Push not delivered ({n['title']}): {n['error'] or 'no reason given'}"})
    for t in db.q("SELECT t.*, j.company FROM tasks t LEFT JOIN jobs j ON j.id=t.job_id WHERE t.status='failed' AND t.finished_at>=?", (since,)):
        at = _local(t["finished_at"])
        if not in_log(at, t["error"]):
            out.append({"at": at, "level": "bad", "source": "task", "why": "", "where": "", "trace": "",
                        "text": f"{t['kind']} gave up" + (f" for {t['company']}" if t["company"] else "") + f": {t['error'] or ''}"})
    floor = datetime.min.replace(tzinfo=UTC)
    out.reverse()               # the sort is stable: of two entries in the same second, the later line comes first
    out.sort(key=lambda p: p["at"] or floor, reverse=True)
    day_ago = datetime.now().astimezone() - timedelta(days=1)
    for p in out:
        p["when"] = stamp(p["at"]) if p["at"] else "earlier"
        p["recent"] = bool(p["at"] and p["at"] >= day_ago)
    return out


# ---- health --------------------------------------------------------------------------------------

_cache: dict = {}


def _launchd_rows(cfg: Config) -> list[tuple]:
    """Daemon and watchdog as launchd sees them (two quick `launchctl` calls), kept for a minute."""
    hit = _cache.get("launchd")
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    from . import selfcheck
    try:
        rows = [r for r in selfcheck.agent_rows(cfg) if r[1] != "Scanner heartbeat"] + selfcheck.watchdog_rows(cfg)
    except Exception:
        log.exception("launchd check failed")
        rows = []
    _cache["launchd"] = (time.monotonic(), rows)
    return rows


def health(cfg: Config, board_rows: list[dict], gaps: list[dict], since: datetime | None, probs: list[dict],
           launchd: bool = True) -> dict:
    """The verdict at the top of the page, and the checks under it: (state, name, detail) with state
    ok / note / warn / bad. Only a scanner that is not searching makes the verdict bad."""
    checks: list[tuple] = []
    limit = quiet_after(cfg)
    n = len(board_rows)
    last = min((b["ago_s"] for b in board_rows if b["ago_s"] is not None), default=None)
    if not n:
        searching = "warn"
        checks.append(("warn", "Board searches", "no boards are being watched yet (Sources adds them)"))
    elif last is None:
        searching = "bad"
        checks.append(("bad", "Board searches", "no board has been searched yet"))
    elif last > limit * 60:
        searching = "bad"
        checks.append(("bad", "Board searches", f"nothing searched for {span(last)}; with {n} boards something is due every few "
                                                "seconds, so the scanner has stopped or the computer was asleep"))
    else:
        searching = "ok"
        checks.append(("ok", "Board searches", f"last one {span(last)} ago"))

    late = [b for b in board_rows if b["state"] == "overdue"]
    if late:
        worst = max(-b["in_s"] for b in late)
        checks.append(("warn", "Schedule", f"{_plural(len(late), 'board')} overdue, the longest by {span(worst)}: "
                                           + ", ".join(b["company"] for b in late[:4]) + ("…" if len(late) > 4 else "")))
    elif n:
        checks.append(("ok", "Schedule", f"all {n} boards searched on time"))

    failing = [b for b in board_rows if b["state"] in ("failing", "retrying")]
    hard = [b for b in failing if b["state"] == "failing"]
    if hard:
        checks.append(("warn", "Board errors", f"{_plural(len(hard), 'board')} failing repeatedly: "
                                               + ", ".join(f"{b['company']} ({b['failures']} in a row)" for b in hard[:4])))
    elif failing:
        checks.append(("note", "Board errors", f"{', '.join(b['company'] for b in failing[:4])} did not answer the last search; "
                                               "retrying on a short delay"))
    elif n:
        checks.append(("ok", "Board errors", "every board answered its last search"))

    if since is None:
        checks.append(("note", "Last 24 hours", "search history starts with the next search"))
    else:
        recorded = (datetime.now().astimezone() - since).total_seconds()
        window = "the last 24 hours" if recorded >= 86400 else f"the {span(recorded)} recorded so far"
        real = [g for g in gaps if not g["restart"]]
        if any(g["ongoing"] for g in gaps):
            checks.append(("bad", "Last 24 hours", f"in a quiet stretch now: {gaps[0]['minutes']} min without a search"))
        elif real:
            checks.append(("warn", "Last 24 hours", f"{_plural(len(real), 'quiet stretch', 'quiet stretches')} in {window}, the longest "
                                                    f"{max(g['minutes'] for g in real)} min (Searches lists them)"))
        elif gaps:
            checks.append(("ok", "Last 24 hours", f"no gaps in {window} apart from {_plural(len(gaps), 'restart')}"))
        else:
            checks.append(("ok", "Last 24 hours", f"no gaps in {window}"))

    from . import selfcheck
    rows = (_launchd_rows(cfg) if launchd else [])
    try:
        rows = rows[:2] + selfcheck.lane_rows(cfg) + rows[2:]
    except Exception:
        log.exception("AI lane check failed")
    for ok, name, detail in rows:
        checks.append(({True: "ok", False: "warn", None: "note"}[ok], name, " ".join(str(detail).split())))

    day = (now() - timedelta(days=1)).isoformat(timespec="seconds")
    p = db.q1("SELECT COUNT(*) n, SUM(delivered=0 AND COALESCE(state,'failed')='failed') bad FROM notifications "
              "WHERE ts>=? AND COALESCE(state,'')<>'disabled'", (day,))
    last_push = db.scalar("SELECT MAX(COALESCE(sent_at, ts)) FROM notifications WHERE delivered=1")
    box = notify.outbox_health()
    if not cfg["notify"]["ntfy"].get("topic"):
        checks.append(("warn", "Phone pushes", "no ntfy topic is set, so nothing reaches your phone"))
    elif p["bad"]:
        checks.append(("warn", "Phone pushes", f"{p['bad']} of {p['n']} pushes in the last 24 hours were not delivered"
                       + (f" (latest: {box['last_failure']['last_error']})" if box["last_failure"] else "")))
    elif box["waiting"] and (box["oldest_minutes"] or 0) >= 10:
        checks.append(("warn", "Phone pushes", f"{_plural(box['waiting'], 'push', 'pushes')} waiting to send, the oldest "
                       f"for {humanize_minutes(box['oldest_minutes'])}; ntfy is not accepting them yet"))
    else:
        checks.append(("ok" if last_push else "note", "Phone pushes",
                       (f"{_plural(p['n'], 'push', 'pushes')} in the last 24 hours, all accepted by ntfy; " if p["n"] else "none needed in the last 24 hours; ")
                       + (f"last one {stamp(last_push, seconds=False)}" if last_push else "none sent yet")))

    recent = [x for x in probs if x["recent"] and x["source"] not in ("AI call", "push", "task")]
    errs, warns = sum(x["level"] == "bad" for x in recent), sum(x["level"] == "warn" for x in recent)
    if errs:
        checks.append(("warn", "Log file", f"{_plural(errs, 'error')} and {_plural(warns, 'warning')} in the last 24 hours (see Problems)"))
    elif warns:
        checks.append(("note", "Log file", f"{_plural(warns, 'warning')} in the last 24 hours, no errors (see Problems)"))
    else:
        checks.append(("ok", "Log file", "no warnings or errors in the last 24 hours"))

    todo = sum(1 for c in checks if c[0] in ("warn", "bad")) - (1 if searching == "bad" else 0)
    if searching == "bad":
        state, headline = "bad", "Not searching"
    elif todo:
        state, headline = "warn", "Searching normally"
    else:
        state, headline = "ok", "Running properly"
    return {"state": state, "headline": headline, "todo": todo, "checks": checks, "last_s": last, "searching": searching}


# ---- page data -----------------------------------------------------------------------------------

def live_data(cfg: Config, launchd: bool = True, _log: dict | None = None) -> dict:
    """Everything the Overview shows; the page re-fetches it every 20 seconds."""
    logf = _log or read_log(cfg)
    names = board_names()
    rows = scan_rows(24)
    since = recording_since()
    gaps = quiet_stretches(rows, cfg, _starts(logf["entries"]))
    brd = boards(cfg)
    probs = problems(logf["entries"])
    hour = [r for r in rows if r["at"] >= datetime.now().astimezone() - timedelta(hours=1)]
    day = (now() - timedelta(days=1)).isoformat(timespec="seconds")
    ai = db.q1("SELECT COUNT(*) n, SUM(ok=0) bad FROM llm_calls WHERE ts>=?", (day,))
    nxt = min((b for b in brd if b["in_s"] is not None), key=lambda b: b["in_s"], default=None)
    recent = sorted((b for b in brd if b["ago_s"] is not None), key=lambda b: b["ago_s"])[:7]
    return {
        "health": health(cfg, brd, gaps, since, probs, launchd=launchd),
        "grid": day_grid(rows, gaps, since, names), "since": since, "since_text": stamp(since, seconds=False) if since else "",
        "kpi": {"boards": len(brd), "on_time": sum(b["state"] in ("ok", "new") for b in brd),
                "hour_checks": sum(r["checks"] for r in hour), "day_checks": sum(r["checks"] for r in rows),
                "day_found": sum(r["found"] for r in rows), "day_matched": sum(r["matched"] for r in rows),
                "pushes": db.scalar("SELECT COUNT(*) FROM notifications WHERE ts>=?", (day,)) or 0,
                "ai": ai["n"] or 0, "ai_bad": ai["bad"] or 0, "rate": round(expected_per_minute(cfg) * 60)},
        "next": nxt, "recent": recent, "updated": timefmt.clock(datetime.now().astimezone(), seconds=True),
        "tz": datetime.now().astimezone().tzname(), "span": span,
        "_shared": {"log": logf, "rows": rows, "gaps": gaps, "boards": brd, "problems": probs, "names": names},
    }


def page_data(cfg: Config, launchd: bool = True) -> dict:
    logf = read_log(cfg)
    d = live_data(cfg, launchd=launchd, _log=logf)
    s = d.pop("_shared")
    tail = s["log"]["entries"][-400:][::-1]
    for e in tail:
        e["when"] = stamp(e["at"]) if e.get("at") else ""
    return {**d, "minutes": minute_list(s["rows"], s["names"]), "hours": by_hour(s["rows"]), "days": by_day(cfg),
            "gaps": s["gaps"], "quiet_after": quiet_after(cfg), "boards": s["boards"],
            "activity": activity(s["log"]["entries"]), "problems": s["problems"],
            "problems_recent": sum(1 for p in s["problems"] if p["recent"] and p["level"] == "bad"),
            "logfile": {"path": s["log"]["path"], "size": s["log"]["size"], "cut": s["log"]["cut"], "tail": tail},
            "stamp": stamp, "keep_days": int(float(cfg["ops"].get("scan_log_days", 30) or 30))}
