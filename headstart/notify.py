"""Push notifications through ntfy.

Anyone who knows an ntfy.sh topic name can read it, so pushes carry only what is
already public on the posting (company, title, location, age, pay) plus a fit score.
Links go to the dashboard, which asks for a password.
"""
from __future__ import annotations

import logging
from datetime import datetime

import httpx

from . import db
from .config import Config
from .util import age_minutes, clip, humanize_minutes, money, now_iso, parse_dt

log = logging.getLogger(__name__)


def _app(cfg) -> str:
    from . import persona
    return persona.app_name(cfg)


def in_quiet_hours(cfg: Config, when: datetime | None = None) -> bool:
    qh = cfg["notify"].get("quiet_hours") or {}
    start, end = qh.get("start"), qh.get("end")
    if not start or not end:
        return False
    t = (when or datetime.now()).strftime("%H:%M")
    return (start <= t < end) if start <= end else (t >= start or t < end)


def send(cfg: Config, title: str, message: str, priority: int = 3, tags: list[str] | None = None,
         click: str | None = None, actions: list[dict] | None = None, kind: str = "system",
         job_id: int | None = None) -> bool:
    nc = cfg["notify"]["ntfy"]
    topic = nc.get("topic") or ""
    record = {"ts": now_iso(), "kind": kind, "job_id": job_id, "title": title,
              "message": message, "priority": priority}
    if not topic:
        db.insert("notifications", {**record, "delivered": 0, "error": "no ntfy topic configured"})
        return False

    if in_quiet_hours(cfg):
        urgent_ok = (cfg["notify"].get("quiet_hours") or {}).get("urgent_breaks_through", True)
        if not (priority >= 5 and urgent_ok):
            priority = 1        # delivered silently; still there in the morning

    payload: dict = {"topic": topic, "title": clip(title, 200), "message": clip(message, 1500),
                     "priority": priority}
    if tags:
        payload["tags"] = tags
    if click:
        payload["click"] = click
    if actions:
        payload["actions"] = actions[:3]
    headers = {"Authorization": f"Bearer {nc['token']}"} if nc.get("token") else {}
    record["priority"] = priority
    try:
        r = httpx.post(nc.get("server") or "https://ntfy.sh", json=payload, headers=headers, timeout=10)
        r.raise_for_status()
        db.insert("notifications", {**record, "delivered": 1})
        return True
    except Exception as e:
        log.error("ntfy send failed: %s", e)
        db.insert("notifications", {**record, "delivered": 0, "error": str(e)[:200]})
        return False


def _dash(cfg: Config, path: str) -> str:
    return (cfg["dashboard"].get("public_url") or "http://localhost:8765").rstrip("/") + path


def _age_text(job: dict) -> str:
    mins = age_minutes(job.get("fresh_at") or job.get("posted_at") or job.get("first_seen_at"))
    if mins is None:
        return "new"
    return "just posted" if mins < 2 else f"posted {humanize_minutes(mins)} ago"


def _facts(job: dict) -> str:
    parts = [_age_text(job), job.get("location") or "location not stated"]
    if job.get("comp_max"):
        parts.append(f"{money(job.get('comp_min'))}–{money(job['comp_max'])}")
    return " · ".join(parts)


def is_urgent(job: dict, cfg: Config) -> bool:
    mins = age_minutes(job.get("fresh_at") or job.get("posted_at") or job.get("first_seen_at"))
    return job.get("tier") == "core" and mins is not None and mins <= cfg["search"]["urgent_minutes"]


def job_found(job: dict, cfg: Config, note: str = "") -> bool:
    """First push: a rule match, sent before any AI has run. Sent at most once per job."""
    if not db.claim_first_push(job["id"]):
        return False
    urgent = is_urgent(job, cfg)
    core = job.get("tier") == "core"
    lines = [_facts(job)]
    extra = []
    if not core:
        extra.append("adjacent role")
    if job.get("fit_score") is not None:
        extra.append(f"fit {job['fit_score']}")
    if job.get("repost_of"):
        extra.append("reposted")
    if note:
        extra.append(note)
    if extra:
        lines.append(" · ".join(extra))
    actions = [{"action": "view", "label": "Review", "url": _dash(cfg, f"/job/{job['id']}")}]
    if job.get("url"):
        actions.append({"action": "view", "label": "Open posting", "url": job["url"]})
    ok = send(cfg, f"{job['title']} · {job['company']}", "\n".join(lines),
              priority=5 if urgent else (4 if core else 3),
              tags=["rotating_light"] if urgent else (["dart"] if core else ["eyes"]),
              click=_dash(cfg, f"/job/{job['id']}"), actions=actions, kind="found", job_id=job["id"])
    db.event(job["id"], "pushed", "urgent" if urgent else ("core" if core else "adjacent"))
    return ok


def packet_ready(job: dict, cfg: Config, blocking: int = 0) -> bool:
    took = None
    if job.get("notified_at"):
        a, b = parse_dt(job["notified_at"]), parse_dt(job.get("ready_at") or now_iso())
        took = (b - a).total_seconds() / 60 if a and b else None
    bits = [f"fit {job.get('fit_score', '?')}"]
    if took is not None:
        bits.append(f"drafted in {humanize_minutes(max(took, 1))}")
    if blocking:
        bits.append(f"{blocking} line{'s' if blocking != 1 else ''} to check")
    return send(cfg, f"Packet ready · {job['title']} · {job['company']}", " · ".join(bits),
                priority=4, tags=["page_facing_up"], click=_dash(cfg, f"/job/{job['id']}"),
                actions=[{"action": "view", "label": "Review packet", "url": _dash(cfg, f"/job/{job['id']}")}],
                kind="ready", job_id=job["id"])


def backlog_digest(jobs: list[dict], cfg: Config) -> bool:
    if not jobs:
        return False
    lines = [f"{j['title']} · {j['company']}" for j in jobs[:6]]
    if len(jobs) > 6:
        lines.append(f"and {len(jobs) - 6} more")
    return send(cfg, f"{len(jobs)} older matching role{'s' if len(jobs) != 1 else ''} found",
                f"Already open when {_app(cfg)} first looked. Scoring them now.\n" + "\n".join(lines),
                priority=2, tags=["card_index_dividers"], click=_dash(cfg, "/pipeline?status=new"),
                kind="digest")


def daily_digest(cfg: Config) -> bool:
    ready = db.q("SELECT title, company FROM jobs WHERE status='ready' ORDER BY priority DESC")
    waiting = db.scalar("SELECT COUNT(*) FROM jobs WHERE status IN ('approved','filled')") or 0
    due = db.q("SELECT title, company FROM jobs WHERE status='applied' AND outcome IS NULL "
               "AND follow_up_at IS NOT NULL AND follow_up_at<=?", (now_iso(),))
    from .util import iso_in
    ivs = db.q("SELECT i.starts_at, i.tz, j.company FROM interviews i JOIN jobs j ON j.id=i.job_id "
               "WHERE i.starts_at>=? AND i.starts_at<=? ORDER BY i.starts_at", (now_iso(), iso_in(hours=24)))
    replies = db.scalar("SELECT COUNT(*) FROM emails WHERE status='pending'") or 0
    if not ready and not waiting and not due and not ivs and not replies:
        return False
    lines = []
    if ivs:
        from .interviews import local_text
        lines += [f"Interview: {i['company']}, {local_text(i['starts_at'], i.get('tz'), cfg)}" for i in ivs]
    if replies:
        lines.append(f"{replies} repl{'ies' if replies != 1 else 'y'} to confirm")
    if ready:
        lines.append(f"{len(ready)} packet{'s' if len(ready) != 1 else ''} ready to review")
        lines += [f"  {j['title']} · {j['company']}" for j in ready[:4]]
    if waiting:
        lines.append(f"{waiting} approved and waiting for you to submit")
    if due:
        lines.append(f"{len(due)} application{'s' if len(due) != 1 else ''} due a follow-up")
        lines += [f"  {j['title']} · {j['company']}" for j in due[:3]]
    return send(cfg, f"{_app(cfg)} this morning", "\n".join(lines), priority=3, tags=["sunrise"],
                click=_dash(cfg, "/today"), kind="digest")


def system_alert(cfg: Config, message: str, key: str | None = None, cooldown_hours: float = 6) -> bool:
    """A problem that needs the user. `key` rate-limits repeats of the same problem."""
    if key and not db.kv_claim_stamp(f"alert:{key}", cooldown_hours * 60):
        return False
    return send(cfg, f"{_app(cfg)} needs attention", message, priority=4, tags=["warning"],
                click=_dash(cfg, "/sources"), kind="alert")


def notify_test(cfg: Config) -> bool:
    return send(cfg, f"{_app(cfg)} test", "Notifications are working. Tap to open the dashboard.",
                priority=3, tags=["white_check_mark"], click=_dash(cfg, "/"), kind="test")
