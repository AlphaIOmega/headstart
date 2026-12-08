"""Interviews: scheduling, the private calendar feed, reminders, debriefs.

Times are entered as local wall-clock time in a chosen time zone and stored in UTC.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import db, notify, persona, timefmt
from .config import Config, timezone_name
from .util import iso_in, now_iso, parse_dt

KINDS = ("screen", "hiring_manager", "technical", "panel", "demo", "final", "other")
KIND_TEXT = {"screen": "Recruiter screen", "hiring_manager": "Hiring manager", "technical": "Technical interview",
             "panel": "Panel", "demo": "Demo presentation", "final": "Final round", "other": "Interview"}
KIND_SHORT = {"screen": "Screen", "hiring_manager": "HM", "technical": "Tech", "panel": "Panel", "demo": "Demo",
              "final": "Final", "other": "Talk"}
ZONES = ("America/Los_Angeles", "America/Denver", "America/Phoenix", "America/Chicago",
         "America/New_York", "America/Anchorage", "Pacific/Honolulu", "UTC")


def zones(cfg: Config) -> tuple[str, ...]:
    """The time zones offered on forms: this install's own first, then the common US ones."""
    mine = timezone_name(cfg)
    return (mine, *(z for z in ZONES if z != mine))


def _zone(name: str | None, cfg: Config) -> ZoneInfo:
    try:
        return ZoneInfo(name or timezone_name(cfg))
    except (ZoneInfoNotFoundError, ValueError):
        try:
            return ZoneInfo(timezone_name(cfg))
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("UTC")


def to_utc(local: str, tz: str | None, cfg: Config) -> str:
    """'2026-11-20T14:30' in tz → UTC ISO string."""
    dt = datetime.fromisoformat(local.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_zone(tz, cfg))
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def local_text(iso: str, tz: str | None, cfg: Config) -> str:
    dt = parse_dt(iso)
    if not dt:
        return ""
    z = _zone(tz, cfg)
    d = dt.astimezone(z)
    return f"{d:%a %b} {d.day}, {timefmt.clock(d)} {d.tzname()}"


def add(job_id: int, starts_local: str, cfg: Config, tz: str = "", minutes: int = 45, kind: str = "other",
        with_whom: str = "", place: str = "", notes: str = "") -> int:
    job = db.job(job_id)
    if not job:
        raise KeyError(job_id)
    kind = kind if kind in KINDS else "other"
    iid = db.insert("interviews", {"job_id": job_id, "starts_at": to_utc(starts_local, tz, cfg),
                                   "minutes": max(10, min(int(minutes or 45), 480)), "tz": tz or None,
                                   "kind": kind, "with_whom": with_whom.strip() or None, "place": place.strip() or None,
                                   "notes": notes.strip() or None, "created_at": now_iso()})
    fields: dict = {"follow_up_at": None}
    rank = {None: 0, "responded": 1, "screen": 2, "interview": 3}
    want = "screen" if kind == "screen" else "interview"
    if job.get("outcome") in rank and rank[job.get("outcome")] < rank[want]:
        fields.update(outcome=want, outcome_at=now_iso())
    if job["status"] in ("approved", "filled"):
        fields.update(status="applied", applied_at=job.get("applied_at") or now_iso())
    db.update("jobs", job_id, fields)
    db.event(job_id, "interview_scheduled", f"{KIND_TEXT[kind]} {local_text(db.q1('SELECT starts_at FROM interviews WHERE id=?', (iid,))['starts_at'], tz, cfg)}")
    db.enqueue("prep", job_id, priority=150, payload={"interview_id": iid})
    return iid


def get(iid: int) -> dict | None:
    return db.q1("SELECT * FROM interviews WHERE id=?", (iid,))


def for_job(job_id: int) -> list[dict]:
    return db.q("SELECT * FROM interviews WHERE job_id=? ORDER BY starts_at", (job_id,))


def upcoming(days: int = 60) -> list[dict]:
    return db.q("SELECT i.*, j.company, j.title FROM interviews i JOIN jobs j ON j.id=i.job_id "
                "WHERE i.starts_at>=? AND i.starts_at<=? ORDER BY i.starts_at", (iso_in(hours=-3), iso_in(days=days)))


def recent(days: int = 30) -> list[dict]:
    return db.q("SELECT i.*, j.company, j.title FROM interviews i JOIN jobs j ON j.id=i.job_id "
                "WHERE i.starts_at<? AND i.starts_at>=? ORDER BY i.starts_at DESC", (iso_in(hours=-3), iso_in(days=-days)))


def save_debrief(iid: int, debrief: str, asked: list[str], rating: int | None) -> None:
    db.update("interviews", iid, {"debrief": debrief.strip() or None, "asked": [a for a in asked if a.strip()],
                                  "rating": rating})
    i = get(iid)
    db.event(i["job_id"], "debrief", f"rated {rating}/5" if rating else "notes saved")


def delete(iid: int) -> None:
    db.x("DELETE FROM interviews WHERE id=?", (iid,))


def remind(cfg: Config) -> int:
    mins = int(cfg["calendar"].get("remind_minutes", 60))
    rows = db.q("SELECT i.*, j.company, j.title FROM interviews i JOIN jobs j ON j.id=i.job_id "
                "WHERE i.reminded=0 AND i.starts_at>? AND i.starts_at<=?", (now_iso(), iso_in(minutes=mins)))
    for r in rows:
        when = local_text(r["starts_at"], r.get("tz"), cfg)
        notify.send(cfg, f"{KIND_TEXT.get(r['kind'], 'Interview')} soon · {r['company']}",
                    f"{when}{' with ' + r['with_whom'] if r.get('with_whom') else ''}. Your prep notes are one tap away.",
                    priority=5, tags=["alarm_clock"], click=notify._dash(cfg, f"/job/{r['job_id']}/prep"),
                    kind="interview", job_id=r["job_id"], key=f"interview:{r['id']}:{r['starts_at']}")
        db.x("UPDATE interviews SET reminded=1 WHERE id=?", (r["id"],))
    return len(rows)


# ---- calendar feed ----------------------------------------------------------------

def feed_token() -> str:
    t = db.kv_get("ics_token")
    if not t:
        t = secrets.token_urlsafe(24)
        db.kv_set("ics_token", t)
    return t


def rotate_token() -> str:
    db.kv_del("ics_token")
    return feed_token()


def _esc(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    out, b = [], line.encode()
    while len(b) > 74:
        cut = 74
        while cut and (b[cut] & 0xC0) == 0x80:
            cut -= 1
        out.append(b[:cut].decode())
        b = b" " + b[cut:]
    out.append(b.decode())
    return "\r\n".join(out)


def _utc(iso: str) -> str:
    return parse_dt(iso).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ics(cfg: Config) -> str:
    base = (cfg["dashboard"].get("public_url") or "").rstrip("/")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ev: list[list[str]] = []
    for i in db.q("SELECT i.*, j.company, j.title FROM interviews i JOIN jobs j ON j.id=i.job_id "
                  "WHERE i.starts_at>=?", (iso_in(days=-60),)):
        end = (parse_dt(i["starts_at"]) + timedelta(minutes=i.get("minutes") or 45)).isoformat()
        desc = f"{i['title']} at {i['company']}.\nPrep: {base}/job/{i['job_id']}/prep" + (f"\n{i['notes']}" if i.get("notes") else "")
        ev.append([f"UID:interview-{i['id']}@headstart", f"DTSTAMP:{stamp}", f"DTSTART:{_utc(i['starts_at'])}",
                   f"DTEND:{_utc(end)}", f"SUMMARY:{_esc(KIND_TEXT.get(i['kind'], 'Interview') + ' · ' + i['company'])}",
                   f"DESCRIPTION:{_esc(desc)}", f"URL:{base}/job/{i['job_id']}/prep",
                   *( [f"LOCATION:{_esc(i['place'])}"] if i.get("place") else []),
                   "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Interview soon", "TRIGGER:-PT30M", "END:VALARM"])
    for j in db.q("SELECT id, company, title, follow_up_at FROM jobs WHERE status='applied' AND outcome IS NULL "
                  "AND follow_up_at IS NOT NULL"):
        d = parse_dt(j["follow_up_at"]).astimezone(_zone(None, cfg)).date()
        ev.append([f"UID:followup-{j['id']}-{d:%Y%m%d}@headstart", f"DTSTAMP:{stamp}", f"DTSTART;VALUE=DATE:{d:%Y%m%d}",
                   f"DTEND;VALUE=DATE:{(d + timedelta(days=1)):%Y%m%d}",
                   f"SUMMARY:{_esc('Follow up · ' + j['company'])}",
                   f"DESCRIPTION:{_esc(j['title'] + chr(10) + base + '/job/' + str(j['id']))}"])
    for o in db.q("SELECT id, company, title, deadline FROM offers WHERE deadline IS NOT NULL AND deadline<>''"):
        try:
            d = datetime.fromisoformat(o["deadline"][:10]).date()
        except ValueError:
            continue
        ev.append([f"UID:offer-{o['id']}@headstart", f"DTSTAMP:{stamp}", f"DTSTART;VALUE=DATE:{d:%Y%m%d}",
                   f"DTEND;VALUE=DATE:{(d + timedelta(days=1)):%Y%m%d}",
                   f"SUMMARY:{_esc('Offer deadline · ' + o['company'])}", f"DESCRIPTION:{_esc(base + '/pay')}"])
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Headstart//Job search//EN", "CALSCALE:GREGORIAN",
             "X-WR-CALNAME:" + _esc(persona.app_name(cfg)), "REFRESH-INTERVAL;VALUE=DURATION:PT30M"]
    for e in ev:
        lines += ["BEGIN:VEVENT", *e, "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"
