"""What happens to a job after it is found. One place for every decision rule.

    ingest      scanner found a posting → store it; rule-certain matches push at once
    triage      (no AI) fetch the description, settle location and pay, push if now certain
    score       (AI) fit analysis → push the unclear ones that clear the bar; queue a draft
    draft       (AI) resume + letter from the career bank
    verify      (AI + rules) truth checks
    render      (no AI) files on disk → status "ready" → second push
"""
from __future__ import annotations

import asyncio
import logging

import httpx

from . import bank, db, notify, sources
from .config import Config, load_profile
from .match import Match, match, match_posting, parse_pay, pay_check, refine
from .sources import Posting
from .util import age_minutes, fingerprint, iso_in, money, now_iso, parse_dt

log = logging.getLogger(__name__)


def priority_for(tier: str, fresh_at, backlog: bool, cfg: Config) -> int:
    p = 50 if tier == "core" else 30
    mins = age_minutes(fresh_at)
    if mins is not None and mins <= cfg["search"]["urgent_minutes"]:
        p += 40
    if backlog:
        p -= 40
    return p


# ---- ingest ----------------------------------------------------------------

def ingest(p: Posting, cfg: Config, *, baseline: bool, last_ok_at: str | None = None) -> dict | None:
    """Store a newly seen posting. Returns {"job_id", "push", "backlog"} for wanted jobs."""
    m = match_posting(p, cfg)
    now = now_iso()
    base = {
        "uid": p.uid, "source": p.source, "board": p.board, "native_id": p.native_id,
        "company": p.company, "title": p.title, "location": p.location,
        "remote": None if p.remote is None else int(p.remote), "workplace": p.workplace,
        "country": p.country, "url": p.url, "apply_url": p.apply_url or p.url,
        "posted_at": p.posted_at, "posted_precise": int(p.posted_precise),
        "first_seen_at": now, "last_seen_at": now,
        "fingerprint": fingerprint(p.company, p.title, p.location),
        "tier": m.tier, "loc_verdict": m.loc, "loc_reason": m.reason, "area": m.area, "rule": m.as_rule(),
    }
    if m.action == "drop":
        db.insert("jobs", {**base, "status": "filtered"})      # kept only so it is not re-examined
        return None

    posted_age = age_minutes(p.posted_at)
    live = (not baseline) and last_ok_at is not None and (age_minutes(last_ok_at) or 1e9) <= 45
    if live:
        # It became visible since the last good scan, whatever the board's own date says.
        newer = p.posted_precise and p.posted_at and parse_dt(p.posted_at) > parse_dt(last_ok_at)
        fresh_at = p.posted_at if newer else last_ok_at
    else:
        fresh_at = p.posted_at or now
    fresh_limit = cfg["search"]["fresh_hours"] * 60
    backlog = baseline and (posted_age is None or posted_age > fresh_limit)
    stale = backlog and posted_age is not None and posted_age > cfg["search"]["backlog_max_age_days"] * 1440

    repost_of = db.scalar(
        "SELECT id FROM jobs WHERE fingerprint=? AND uid<>? AND status<>'filtered' AND first_seen_at>? "
        "ORDER BY id DESC LIMIT 1", (base["fingerprint"], p.uid, iso_in(days=-90)))
    prio = priority_for(m.tier, fresh_at, backlog, cfg)
    row = {**base, "description": p.description, "department": p.department, "comp": p.comp,
           "comp_min": p.comp_min, "comp_max": p.comp_max, "questions": p.questions,
           "fresh_at": fresh_at, "repost_of": repost_of, "backlog": int(backlog), "priority": prio,
           "status": "new", "stage": "triage"}
    if stale:
        row.update(status="skipped", stage=None,
                   skip_reason=f"already {int(posted_age // 1440)} days old when first seen")
    job_id = db.insert("jobs", row)
    db.event(job_id, "discovered", m.reason)
    if stale:
        return {"job_id": job_id, "push": False, "backlog": False}

    if pay_check(p.comp_min, p.comp_max, cfg) == "below_floor":
        db.set_status(job_id, "low_fit", stage=None,
                      skip_reason=f"pay tops out at {money(p.comp_max)}, below your floor")
        return {"job_id": job_id, "push": False, "backlog": False}

    db.enqueue("triage", job_id, priority=prio + 100)
    return {"job_id": job_id, "push": m.action == "push" and not backlog, "backlog": backlog}


def add_manual(cfg: Config, url: str, company: str, title: str, location: str = "",
               description: str = "") -> int:
    """A role the user found themselves (LinkedIn, a referral). Never location-filtered."""
    now = now_iso()
    uid = f"manual:{url or company + '|' + title}"
    existing = db.job_by_uid(uid)
    if existing:
        return existing["id"]
    m = match(title, location or None, cfg)
    job_id = db.insert("jobs", {
        "uid": uid, "source": "manual", "board": "manual", "native_id": url, "company": company,
        "title": title, "location": location or None, "url": url or None, "apply_url": url or None,
        "description": description or None, "first_seen_at": now, "last_seen_at": now, "fresh_at": now,
        "fingerprint": fingerprint(company, title, location), "manual": 1,
        "tier": m.tier if m.wanted else "core", "loc_verdict": "yes", "loc_reason": "added by you",
        "rule": {"reason": "added by you"}, "priority": 120, "status": "new", "stage": "scoring",
        "notified_at": now,
    })
    db.event(job_id, "discovered", "added by you")
    db.enqueue("score", job_id, priority=120)
    return job_id


async def add_from_ats_url(cfg: Config, url: str) -> int | None:
    """A posting URL from a supported board: fetch it and treat it as user-added."""
    from .sources.resolver import parse_job_url
    ref = parse_job_url(url)
    if not ref:
        return None
    mod = sources.get(ref["source"])
    async with httpx.AsyncClient(follow_redirects=True,
                                 headers={"User-Agent": cfg["scan"]["user_agent"]}) as client:
        postings = await mod.fetch_list(client, ref["board"], "", cfg)
        p = next((x for x in postings if x.native_id == ref["native_id"]), None)
        if p is None:
            return None
        existing = db.job_by_uid(p.uid)
        if existing:
            if existing["status"] in ("filtered", "skipped", "low_fit"):
                db.update("jobs", existing["id"], {"status": "new", "stage": "triage", "manual": 1,
                                                   "priority": 120, "notified_at": now_iso(),
                                                   "skip_reason": None})
                db.enqueue("triage", existing["id"], priority=220)
            return existing["id"]
    info = ingest(p, cfg, baseline=False)
    if info is None:        # the rules would drop it, but the user asked for it
        row = db.job_by_uid(p.uid)
        db.update("jobs", row["id"], {"status": "new", "stage": "triage", "priority": 120})
        db.enqueue("triage", row["id"], priority=220)
        info = {"job_id": row["id"]}
    db.update("jobs", info["job_id"], {"manual": 1, "notified_at": now_iso(), "backlog": 0})
    return info["job_id"]


# ---- triage ----------------------------------------------------------------

def _fetch_detail(job: dict, cfg: Config) -> dict:
    mod = sources.get(job["source"])
    if not mod or not job.get("native_id"):
        return {}

    async def go():
        async with httpx.AsyncClient(follow_redirects=True,
                                     headers={"User-Agent": cfg["scan"]["user_agent"]}) as client:
            return await mod.fetch_detail(client, job["board"], job["native_id"], cfg)
    return asyncio.run(go())


def triage(job_id: int, cfg: Config, attempt: int = 1) -> None:
    job = db.job(job_id)
    if not job or job["status"] != "new":
        return
    needs_detail = (not job.get("description")
                    or (job["source"] == "greenhouse" and job.get("questions") is None)
                    or "locations" in (job.get("location") or "").lower())
    if needs_detail and job["source"] != "manual":
        try:
            d = _fetch_detail(job, cfg)
        except Exception as e:
            if attempt < 3:
                raise
            log.warning("detail fetch failed for job %s: %s", job_id, e)
            d = {}
        upd = {k: d[k] for k in ("description", "questions", "comp", "comp_min", "comp_max", "workplace",
                                 "department", "url", "apply_url") if d.get(k) and not job.get(k)}
        if d.get("location") and d["location"] != job.get("location"):
            upd["location"] = d["location"]
        if d.get("posted_at") and (not job.get("posted_at") or not job.get("posted_precise")):
            upd.update(posted_at=d["posted_at"], posted_precise=1)
            if job.get("backlog") or not job.get("fresh_at"):
                upd["fresh_at"] = d["posted_at"]
        if upd:
            db.update("jobs", job_id, upd)
            job = db.job(job_id)

    if not job.get("comp_max"):
        lo, hi = parse_pay(job.get("description"))
        if hi:
            db.update("jobs", job_id, {"comp_min": lo, "comp_max": hi,
                                       "comp": job.get("comp") or f"{lo:,}–{hi:,} USD (from the description)"})
            job = db.job(job_id)

    if job.get("manual"):
        m = Match(tier=job.get("tier") or "core", loc="yes", reason="added by you")
    else:
        m = match(job["title"], job.get("location"), cfg, bool(job.get("remote")) or None,
                  job.get("workplace"), job.get("country"))
        m = refine(m, job.get("description"), cfg)
        db.update("jobs", job_id, {"tier": m.tier, "loc_verdict": m.loc, "loc_reason": m.reason,
                                   "area": m.area, "rule": m.as_rule()})
        if m.action == "drop":
            db.set_status(job_id, "filtered", stage=None, skip_reason=m.reason)
            return
        if pay_check(job.get("comp_min"), job.get("comp_max"), cfg) == "below_floor":
            db.set_status(job_id, "low_fit", stage=None,
                          skip_reason=f"pay tops out at {money(job['comp_max'])}, below your floor")
            return

    job = db.job(job_id)
    if m.loc == "yes" and not job.get("notified_at") and not job.get("backlog"):
        notify.job_found(job, cfg)
        job = db.job(job_id)        # the checks below read notified_at; a stale copy pushed twice

    if bank.problems(load_profile(cfg)):
        db.set_stage(job_id, "waiting for career bank")
        if not job.get("notified_at") and not job.get("backlog"):
            notify.job_found(db.job(job_id), cfg, note="not scored: career bank incomplete")
        return
    db.set_stage(job_id, "scoring")
    db.enqueue("score", job_id, priority=job.get("priority") or 0)
    if engine_down() and not job.get("notified_at") and not job.get("backlog"):
        notify.job_found(db.job(job_id), cfg, note="not scored yet; location unclear")


# ---- after scoring ---------------------------------------------------------

def after_score(job_id: int, fit: dict, cfg: Config) -> None:
    job = db.job(job_id)
    ai = cfg["ai"]
    score = fit["score"]
    loc = (fit.get("location") or {})
    if loc.get("verdict") == "no" and not job.get("manual"):
        db.set_status(job_id, "low_fit", stage=None, skip_reason=f"location: {loc.get('note', '')}"[:200])
        return
    if pay_check(job.get("comp_min"), job.get("comp_max"), cfg) == "below_floor" and not job.get("manual"):
        db.set_status(job_id, "low_fit", stage=None,
                      skip_reason=f"pay tops out at {money(job['comp_max'])}, below your floor")
        return

    if not job.get("notified_at") and not job.get("backlog") and score >= ai["notify_min_fit"]:
        notify.job_found(job, cfg, note=fit.get("one_line", ""))

    auto = (job.get("tier") in ai.get("auto_draft_tiers", ["core"]) or job.get("manual")) \
        and (not job.get("backlog") or ai.get("auto_draft_backlog"))
    if score >= ai["auto_draft_min_fit"] and auto:
        request_draft(job_id, priority=(job.get("priority") or 0) + 5)
    elif score >= fresh_draft_line(cfg) and is_fresh_core(job, cfg):
        # Being among the first applicants is the edge: a fresh core role in the "your call" band is
        # drafted now instead of after a tap. It still goes through the fact check and waits for approval.
        db.event(job_id, "auto_draft", f"fresh role scored {score}: drafted without waiting for a request")
        request_draft(job_id, priority=(job.get("priority") or 0) + 5)
    elif score < ai.get("low_fit_below", 50):
        db.set_status(job_id, "low_fit", stage=None)
    else:
        db.set_stage(job_id, "scored")      # good score, but drafted only when asked


def fresh_draft_line(cfg: Config) -> int:
    """The score from which a fresh core role is drafted unasked. Never under the low-fit line."""
    ai = cfg["ai"]
    return max(int(ai.get("fresh_draft_min_fit", ai["auto_draft_min_fit"])), int(ai.get("low_fit_below", 50)))


def is_fresh_core(job: dict, cfg: Config) -> bool:
    """Found live by the scanner (not backlog, not added by hand), an auto-draft tier, and still inside
    search.fresh_hours of when it appeared."""
    if job.get("backlog") or job.get("manual") or job.get("tier") not in cfg["ai"].get("auto_draft_tiers", ["core"]):
        return False
    mins = age_minutes(job.get("fresh_at"))
    return mins is not None and mins <= float(cfg["search"]["fresh_hours"]) * 60


def request_draft(job_id: int, notes: str = "", priority: int = 200) -> None:
    job = db.job(job_id)
    fields = {"stage": "drafting", "error": None}
    if job["status"] in ("low_fit", "skipped", "filtered", "ready"):
        fields["status"] = "new"
    db.update("jobs", job_id, fields)
    db.enqueue("draft", job_id, priority=priority, payload={"notes": notes})


def is_latest(job_id: int, packet_id: int) -> bool:
    latest = db.latest_packet(job_id)
    return bool(latest and latest["id"] == packet_id)


def finish_packet(job_id: int, cfg: Config, packet_id: int | None = None) -> None:
    """Render a checked packet (the latest when no id is given), mark the job ready, send the second push."""
    from . import render, tailor, truth
    packet = db.packet(packet_id) if packet_id else db.latest_packet(job_id)
    files = render.render_packet(packet["id"], cfg)
    if (files.get("pages") or 1) > 1:
        t = db.packet(packet["id"]).get("truth") or {"flags": []}
        t.setdefault("flags", []).append({"key": "layout", "level": "warn", "kind": "length", "resolved": None,
                                          "message": f"resume runs to {files['pages']} pages even at the smallest font; trim a bullet or two"})
        db.update("packets", packet["id"], {"truth": t})
    try:
        from . import atscheck
        ats = atscheck.check(packet["id"], cfg)
        if ats["passed"] < ats["total"]:
            t = db.packet(packet["id"]).get("truth") or {"flags": []}
            failed = [c["name"] for c in ats["checks"] if not c["ok"]]
            t.setdefault("flags", []).append({"key": "layout", "level": "warn", "kind": "ats", "resolved": None,
                                              "message": "ATS read-back: " + "; ".join(failed).lower()})
            db.update("packets", packet["id"], {"truth": t})
    except Exception:
        log.exception("ATS check failed for packet %s", packet["id"])
    job = db.job(job_id)
    if not is_latest(job_id, packet["id"]):
        # A newer version was drafted while this one was being built: keep the files, publish nothing.
        db.event(job_id, "stale_result", f"files for version {packet['version']} were built after a newer draft")
        return
    if job["status"] in ("new", "low_fit", "ready"):
        db.set_status(job_id, "ready", stage=None, ready_at=now_iso(), error=None)
    else:
        db.set_stage(job_id, None)
    packet = db.packet(packet["id"])
    notify.packet_ready(db.job(job_id), cfg, blocking=len(truth.blocking(packet.get("truth"))), packet_id=packet["id"])
    if tailor.custom_questions(job) and not packet.get("answers"):
        db.enqueue("answer", job_id, priority=(job.get("priority") or 0))


# ---- restart reconciliation -------------------------------------------------

def _open(kind: str, job_id: int, key: str | None = None) -> bool:
    return bool(db.scalar("SELECT 1 FROM tasks WHERE kind=? AND job_id=? AND status IN ('queued','running') "
                          "AND (? IS NULL OR COALESCE(op_key,'')=?)", (kind, job_id, key, key or "")))


def reconcile(cfg: Config) -> int:
    """Each stage commits its result and then queues the next step. If Headstart stopped between the two, the
    role would sit at that stage forever; this pass, run at start and after lost work is recovered, queues the
    missing next step. Returns how many roles it moved on."""
    n = 0
    for j in db.q("SELECT id, stage, priority FROM jobs WHERE status='new' AND stage IN ('triage','scoring')"):
        kind = "triage" if j["stage"] == "triage" else "score"
        if not _open(kind, j["id"]):
            db.enqueue(kind, j["id"], priority=(j.get("priority") or 0) + 100)
            db.event(j["id"], "recovered", f"{kind} was queued again after a restart")
            n += 1
    for j in db.q("SELECT id, stage, status, priority FROM jobs WHERE status IN ('new','low_fit','ready','approved','filled') "
                  "AND stage IN ('drafting','checking facts','rendering')"):
        p = db.latest_packet(j["id"])
        if j["stage"] == "drafting":
            if not p and not _open("draft", j["id"]):
                request_draft(j["id"], priority=(j.get("priority") or 0) + 5)
                db.event(j["id"], "recovered", "the draft was queued again after a restart")
                n += 1
            if not p or p.get("truth") is not None:
                continue
        if not p:
            continue
        key = f"packet:{p['id']}"
        if p.get("truth") is None:
            if not _open("verify", j["id"], key) and not _open("draft", j["id"]):
                db.enqueue("verify", j["id"], priority=(j.get("priority") or 0) + 6, payload={"packet_id": p["id"]}, key=key)
                db.event(j["id"], "recovered", f"the fact check for version {p['version']} was queued again after a restart")
                n += 1
        elif not _open("render", j["id"], key) and not _open("verify", j["id"], key):
            db.enqueue("render", j["id"], priority=500, payload={"packet_id": p["id"]}, key=key)
            db.event(j["id"], "recovered", f"files for version {p['version']} were queued again after a restart")
            n += 1
    return n


def stuck(minutes: int = 30) -> list[dict]:
    """Roles sitting in a working stage with nothing queued or running for them, for longer than `minutes`."""
    from .util import age_minutes
    out = []
    for j in db.q("SELECT id, title, company, stage, status FROM jobs WHERE stage IN "
                  "('triage','scoring','drafting','checking facts','rendering') AND status NOT IN ('closed','skipped','filtered')"):
        if db.scalar("SELECT 1 FROM tasks WHERE job_id=? AND status IN ('queued','running')", (j["id"],)):
            continue
        last = db.scalar("SELECT MAX(COALESCE(finished_at, started_at, created_at)) FROM tasks WHERE job_id=?", (j["id"],))
        age = age_minutes(last) if last else None
        if age is None or age >= minutes:
            j["idle_minutes"] = age
            out.append(j)
    return out


# ---- engine health ---------------------------------------------------------

def engine_down() -> dict | None:
    state = db.kv_get("engine_down")
    if state and state.get("until", "") > now_iso():
        return state
    return None


def mark_engine_down(cfg: Config, reason: str, minutes: int, key: str, until: str | None = None) -> str:
    until = until or iso_in(minutes=minutes)
    db.kv_set("engine_down", {"until": until, "reason": reason, "key": key})
    db.delay_llm_tasks(until)
    notify.system_alert(cfg, f"{reason} AI scoring and drafting are paused; new roles still arrive, unscored.",
                        key=key)
    push_waiting_unscored(cfg)
    return until


def push_waiting_unscored(cfg: Config) -> int:
    """While the model is unavailable, do not sit on roles that are waiting for a score."""
    rows = db.q("SELECT * FROM jobs WHERE status='new' AND notified_at IS NULL AND backlog=0 "
                "AND stage='scoring' AND tier IN ('core','adjacent')")
    for job in rows:
        notify.job_found(job, cfg, note="not scored yet; location unclear")
    return len(rows)


def mark_engine_up() -> None:
    if db.kv_get("engine_down"):
        db.kv_del("engine_down")
