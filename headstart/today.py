"""Today: one ranked list of what to do now, a daily goal and a streak."""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from . import db, truth
from .config import Config
from .util import age_minutes, now_iso, parse_dt


def urgency(job: dict, cfg: Config) -> float:
    """Fit weighted by freshness: a posting loses half its urgency every half_life_hours."""
    hl = float(cfg["today"].get("half_life_hours", 24)) * 60
    mins = age_minutes(job.get("fresh_at") or job.get("posted_at") or job.get("first_seen_at")) or 0
    fit = (job.get("fit_score") or 55) / 100
    return round(100 * fit * math.pow(0.5, mins / hl), 1)


def _local_day(iso: str) -> str:
    dt = parse_dt(iso)
    return dt.astimezone().strftime("%Y-%m-%d") if dt else ""


def goal_state(cfg: Config) -> dict:
    goal = int(cfg["today"].get("daily_goal", 2))
    days = {}
    for r in db.q("SELECT applied_at FROM jobs WHERE applied_at>=?", ((datetime.now() - timedelta(days=60)).astimezone().isoformat(),)):
        d = _local_day(r["applied_at"])
        days[d] = days.get(d, 0) + 1
    today = datetime.now().strftime("%Y-%m-%d")
    streak, d = 0, datetime.now()
    if days.get(today, 0) < goal:          # today still in progress: count from yesterday
        d -= timedelta(days=1)
    while days.get(d.strftime("%Y-%m-%d"), 0) >= goal:
        streak += 1
        d -= timedelta(days=1)
    week = sum(v for k, v in days.items() if k >= (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d"))
    return {"goal": goal, "done": days.get(today, 0), "streak": streak, "week": week}


def queue(cfg: Config) -> dict:
    from . import careers, followup, interviews, radar
    ready = db.q("SELECT * FROM jobs WHERE status='ready'")
    for j in ready:
        p = db.latest_packet(j["id"])
        j["blocking"] = len(truth.blocking((p or {}).get("truth"))) if p else 0
        j["urgency"] = urgency(j, cfg)
    ready.sort(key=lambda j: -j["urgency"])
    submit = db.q("SELECT * FROM jobs WHERE status IN ('approved','filled') ORDER BY approved_at")
    for j in submit:
        j["urgency"] = urgency(j, cfg)
    scored = db.q("SELECT * FROM jobs WHERE status='new' AND stage='scored' AND backlog=0")
    for j in scored:
        j["urgency"] = urgency(j, cfg)
    scored = sorted(scored, key=lambda j: -j["urgency"])[:5]
    ivs = [i for i in interviews.upcoming(days=2)]
    for i in ivs:
        i["when"] = interviews.local_text(i["starts_at"], i.get("tz"), cfg)
    return {"ready": ready, "submit": submit, "scored": scored, "followups": followup.due(),
            "replies": radar.pending(), "interviews": ivs, "goal": goal_state(cfg),
            "careers_due": careers.due_count(cfg),
            "nothing": not (ready or submit or scored or ivs or followup.due() or radar.pending())}
