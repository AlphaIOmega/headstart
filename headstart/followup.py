"""Follow-up Autopilot. Headstart drafts; the person sends from their own mail. Nothing is sent here."""
from __future__ import annotations

from . import db, truth
from .config import Config, load_profile
from .prompts_more import FOLLOWUP_SCHEMA, followup_prompt
from .util import age_minutes, iso_in, now_iso


def due() -> list[dict]:
    return db.q("SELECT * FROM jobs WHERE status='applied' AND outcome IS NULL AND follow_up_at IS NOT NULL "
                "AND follow_up_at<=? ORDER BY follow_up_at", (now_iso(),))


def latest_draft(job_id: int) -> dict | None:
    return db.q1("SELECT * FROM drafts WHERE job_id=? AND kind='followup' ORDER BY id DESC LIMIT 1", (job_id,))


def draft(job_id: int, engine, cfg: Config) -> dict:
    job = db.job(job_id)
    profile = load_profile(cfg)
    nth = (job.get("follow_ups") or 0) + 1
    days = int((age_minutes(job.get("applied_at")) or 0) // 1440)
    out = engine.call("followup", followup_prompt(job, profile, nth, days, job.get("fit") or {}), FOLLOWUP_SCHEMA,
                      model=cfg["ai"]["models"].get("followup", "sonnet"), job_id=job_id)
    payload = {k: (out.get(k) or "").strip() if k != "source_ids" else list(out.get("source_ids") or [])
               for k in ("subject", "body", "linkedin_note", "source_ids")}
    payload["nth"] = nth
    flags = truth.text_flags(payload["body"] + "\n" + payload["linkedin_note"], payload["source_ids"], profile)
    if len(payload["linkedin_note"]) > 300:
        flags.append(f"the LinkedIn note is {len(payload['linkedin_note'])} characters; LinkedIn allows 300")
    did = db.insert("drafts", {"job_id": job_id, "kind": "followup", "payload": payload, "flags": flags,
                               "created_at": now_iso()})
    db.event(job_id, "follow_up_drafted", f"follow-up {nth}")
    return db.q1("SELECT * FROM drafts WHERE id=?", (did,))


def mark_sent(job_id: int, cfg: Config) -> None:
    job = db.job(job_id)
    n = (job.get("follow_ups") or 0) + 1
    t = cfg["tracking"]
    nxt = iso_in(days=int(t.get("second_follow_up_days", 10))) if n < int(t.get("max_follow_ups", 2)) else None
    db.update("jobs", job_id, {"follow_ups": n, "follow_up_at": nxt})
    db.event(job_id, "followed_up", f"follow-up {n} sent by you" + ("" if nxt else "; no more reminders"))


def snooze(job_id: int, cfg: Config, days: int | None = None) -> None:
    d = days or int(cfg["tracking"].get("snooze_days", 3))
    db.update("jobs", job_id, {"follow_up_at": iso_in(days=d)})
    db.event(job_id, "follow_up_snoozed", f"{d} days")


def give_up(job_id: int) -> None:
    db.update("jobs", job_id, {"follow_up_at": None, "outcome": "no_response", "outcome_at": now_iso()})
    db.event(job_id, "outcome:no_response", "you stopped following up")


def housekeeping(cfg: Config, engine_available: bool = True) -> dict:
    """Stop reminders that no longer make sense; queue drafts for the ones coming due."""
    stopped = 0
    for j in db.q("SELECT id, outcome, posting_closed_at FROM jobs WHERE follow_up_at IS NOT NULL "
                  "AND (outcome IS NOT NULL OR posting_closed_at IS NOT NULL OR status<>'applied')"):
        why = f"outcome is {j['outcome']}" if j["outcome"] else "the posting was taken down"
        db.update("jobs", j["id"], {"follow_up_at": None})
        db.event(j["id"], "follow_up_stopped", why)
        stopped += 1
    queued = 0
    if engine_available:
        soon = db.q("SELECT id, follow_ups FROM jobs WHERE status='applied' AND outcome IS NULL "
                    "AND follow_up_at IS NOT NULL AND follow_up_at<=?", (iso_in(days=1),))
        for j in soon:
            d = latest_draft(j["id"])
            if not d or (d.get("payload") or {}).get("nth") != (j.get("follow_ups") or 0) + 1:
                if db.enqueue("followup", j["id"], priority=60):
                    queued += 1
    return {"stopped": stopped, "queued": queued}
