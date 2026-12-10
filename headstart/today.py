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


def annotate_submit(j: dict, cfg: Config) -> dict:
    """For an approved or prefilled role: the row's honest state text, its class and where it should lead."""
    from . import approval
    from .apply import runs
    p = db.latest_packet(j["id"])
    st = approval.state(j, p, cfg) if p else {"kind": "none"}
    if st["kind"] == "stale":
        # Approved, then changed (an edit, a new version, a changed answer): show what changed before approving again.
        j["row_state"], j["row_class"], j["row_href"] = ("review the updated version", "bad", f"/job/{j['id']}/diff")
    elif st["kind"] != "current":
        j["row_state"], j["row_class"], j["row_href"] = (
            f"version {p['version'] if p else '?'} needs your approval", "bad", f"/job/{j['id']}#job")
    elif runs.suggested(j["id"]):
        j["row_state"], j["row_class"], j["row_href"] = ("the site appears to show a confirmation: confirm submitted",
                                                         "go", f"/job/{j['id']}/apply#submit")
    elif j["status"] == "filled":
        n = ((runs.latest(j["id"]) or {}).get("counts") or {}).get("filled") or 0
        text = (f"{n} field{'s' if n != 1 else ''} filled. Review before submitting" if n
                else "prefill opened: check the form, then submit")
        j["row_state"], j["row_class"], j["row_href"] = (text, "go", f"/job/{j['id']}/apply")
    else:
        j["row_state"], j["row_class"], j["row_href"] = ("open the apply kit", "go", f"/job/{j['id']}/apply")
    return j


def review_queue(cfg: Config) -> list[dict]:
    """Roles with a packet ready for review, most urgent first (ties by id, so the order is stable)."""
    ready = db.q("SELECT * FROM jobs WHERE status='ready'")
    for j in ready:
        p = db.latest_packet(j["id"])
        j["blocking"] = len(truth.blocking((p or {}).get("truth"))) if p else 0
        j["checked"] = bool(p) and not truth.gate(p)          # the fact check passed; only approval is left
        lines = {i["key"] for i in truth.packet_items(p)} if p else set()
        j["first_claim"] = next((f["key"] for f in truth.blocking((p or {}).get("truth")) if f["key"] in lines), None)
        j["version"] = p["version"] if p else None
        j["urgency"] = urgency(j, cfg)
    ready.sort(key=lambda j: (-j["urgency"], j["id"]))
    return ready


def next_in_review(cfg: Config, job_id: int) -> dict | None:
    """The packet after this one in the review queue (the first one if this role has left the queue)."""
    order = review_queue(cfg)
    ids = [j["id"] for j in order]
    if job_id in ids:
        i = ids.index(job_id)
        return order[i + 1] if i + 1 < len(order) else None
    return order[0] if order else None


def queue(cfg: Config) -> dict:
    from . import careers, followup, interviews, onboarding, radar
    ready = review_queue(cfg)
    submit = db.q("SELECT * FROM jobs WHERE status IN ('approved','filled') ORDER BY approved_at")
    for j in submit:
        j["urgency"] = urgency(j, cfg)
        annotate_submit(j, cfg)
    scored = db.q("SELECT * FROM jobs WHERE status='new' AND stage='scored' AND backlog=0")
    for j in scored:
        j["urgency"] = urgency(j, cfg)
    scored = sorted(scored, key=lambda j: -j["urgency"])[:5]
    ivs = [i for i in interviews.upcoming(days=2)]
    for i in ivs:
        i["when"] = interviews.local_text(i["starts_at"], i.get("tz"), cfg)
    out = {"ready": ready, "submit": submit, "scored": scored, "followups": followup.due(),
           "replies": radar.pending(), "interviews": ivs, "goal": goal_state(cfg),
           "careers_due": careers.due_count(cfg),
           "linkedin_export": onboarding.linkedin_requested(),
           "push_on": bool(((cfg.get("notify") or {}).get("ntfy") or {}).get("topic")),
           "radar_on": bool((cfg.get("radar") or {}).get("enabled"))}
    out["nothing"] = not (ready or submit or scored or ivs or out["followups"] or out["replies"])
    out["actions"] = actions(cfg, out)
    out["status"] = status_line(cfg)
    return out


# ---- one next action and a short queue (WP1) ----------------------------------------------------------------
#
# Every waiting item gets a rank from its kind, so the order is stable and explainable: a time-sensitive thing
# (an interview within a day, a reply to confirm, a site confirmation to record) outranks a fresh role. Within a
# kind, the most urgent first (fit weighted by freshness), then by id.

RANK = {"interview_soon": 100, "reply": 90, "confirm": 85, "claims": 80, "review": 70, "submit": 65,
        "interview": 60, "followup": 50, "lead": 30, "careers": 20, "linkedin_export": 10}
WHY = {"interview_soon": "An interview within a day comes first.",
       "reply": "A reply may need an answer soon, so it comes before new roles.",
       "confirm": "Recording a submission keeps follow-ups and Applications right.",
       "claims": "A packet with lines to check is the most urgent one ready for you.",
       "review": "The most urgent packet waiting for your review: fit weighted by how fresh the posting is.",
       "submit": "Approved and waiting for you to apply.",
       "interview": "An interview in the next two days.",
       "followup": "No reply logged since you applied.",
       "lead": "A scored role without a packet yet.",
       "careers": "Careers pages Headstart cannot read for you.",
       "linkedin_export": "You asked LinkedIn for your data export during Setup; adding it fills in your career bank."}


def _since(iso: str | None) -> str:
    """"just now", "5 hours ago", "2 days ago": local-time-free wording for how long ago something was."""
    mins = int(age_minutes(iso) or 0) if iso else 0
    if mins < 60:
        return "just now"
    if mins < 48 * 60:
        h = mins // 60
        return f"{h} hour{'s' if h != 1 else ''} ago"
    return f"{mins // 1440} days ago"


def actions(cfg: Config, q: dict) -> list[dict]:
    """Every waiting item as {kind, heading, detail, action, href, why}, in the order to do them."""
    from datetime import datetime, timezone
    from .apply import runs
    out = []
    soon = datetime.now(timezone.utc) + timedelta(hours=24)
    for i in q["interviews"]:
        dt = parse_dt(i["starts_at"])
        kind = "interview_soon" if dt and dt <= soon else "interview"
        out.append({"kind": kind, "u": 0, "id": i["id"], "heading": f"Interview {i['when']}",
                    "detail": f"{i['company']}" + (f" · with {i['with_whom']}" if i.get("with_whom") else ""),
                    "action": "Open prep", "href": f"/job/{i['job_id']}/prep"})
    for r in q["replies"]:
        out.append({"kind": "reply", "u": 0, "id": r["id"], "heading": f"Reply from {r.get('company') or 'an employer'} to confirm",
                    "detail": f"Looks like {r.get('kind_text') or 'a reply'}. Confirm it, choose another application or dismiss it.",
                    "action": "Check the reply", "href": "/replies"})
    for j in q["submit"]:
        if runs.suggested(j["id"]):
            out.append({"kind": "confirm", "u": j["urgency"], "id": j["id"], "heading": "The site appears to show a confirmation",
                        "detail": f"{j['title']} · {j['company']}. Only you can say it was submitted.",
                        "action": "Confirm submitted", "href": f"/job/{j['id']}/apply#submit"})
    for j in q["ready"]:
        v = j.get("version") or "?"
        if j["blocking"]:
            n = j["blocking"]
            out.append({"kind": "claims", "u": j["urgency"], "id": j["id"],
                        "heading": f"{j['company']} packet v{v}: {'one line' if n == 1 else f'{n} lines'} to check",
                        "detail": j["title"], "action": "Jump to first claim" if j.get("first_claim") else "Review packet",
                        "href": f"/job/{j['id']}?queue=review#" + ("line-" + j["first_claim"].replace(":", "-")
                                                                   if j.get("first_claim") else "packet")})
        elif j.get("checked"):
            out.append({"kind": "review", "u": j["urgency"], "id": j["id"],
                        "heading": f"{j['company']}: version {v} can be reviewed and approved",
                        "detail": j["title"], "action": f"Review and approve version {v}",
                        "href": f"/job/{j['id']}?queue=review#job"})
        else:
            out.append({"kind": "review", "u": j["urgency"], "id": j["id"], "heading": f"Review the {j['company']} packet (v{v})",
                        "detail": j["title"], "action": "Review packet",
                        "href": f"/job/{j['id']}?queue=review#job"})
    for j in q["submit"]:
        if not runs.suggested(j["id"]):
            out.append({"kind": "submit", "u": j["urgency"], "id": j["id"], "heading": j["row_state"][:1].upper() + j["row_state"][1:],
                        "detail": f"{j['title']} · {j['company']}", "action": "Open apply kit" if j["row_class"] == "go" else "Review and approve",
                        "href": j["row_href"]})
    for j in q["followups"]:
        out.append({"kind": "followup", "u": 0, "id": j["id"], "heading": f"Follow up with {j['company']}",
                    "detail": f"{j['title']} · applied {(age_minutes(j.get('applied_at')) or 0) // 1440:.0f} days ago",
                    "action": "See the draft", "href": f"/job/{j['id']}#followup"})
    for j in q["scored"]:
        out.append({"kind": "lead", "u": j["urgency"], "id": j["id"], "heading": f"{j['title']} at {j['company']}",
                    "detail": ((j.get("fit") or {}).get("one_line") or "Scored, no packet yet"),
                    "action": "Open role", "href": f"/job/{j['id']}"})
    if q.get("careers_due"):
        n = q["careers_due"]
        out.append({"kind": "careers", "u": 0, "id": 0, "heading": f"{n} careers page{'s' if n != 1 else ''} to check",
                    "detail": "Headstart cannot read these for you.", "action": "Take a look", "href": "/careers"})
    if q.get("linkedin_export"):
        out.append({"kind": "linkedin_export", "u": 0, "id": 0, "heading": "Add your LinkedIn data export when it arrives",
                    "detail": f"Requested {_since(q['linkedin_export'].get('at'))}. LinkedIn emails the download link, "
                              "sometimes up to 24 hours later.",
                    "action": "Add the export", "href": "/setup/history"})
    out.sort(key=lambda a: (-RANK[a["kind"]], -(a["u"] or 0), a["id"]))
    for a in out:
        a["why"] = WHY[a["kind"]]
    return out


def status_line(cfg: Config) -> dict | None:
    """The one setup or outage status that affects the next action, if any: {text, action, href, level}."""
    from . import pipeline
    down = pipeline.engine_down()
    if down:
        return {"level": "bad", "text": f"Drafting is paused: {down.get('reason', 'the AI is unavailable')}",
                "action": "Use the manual kit or check AI", "href": "/setup/ai"}
    if (cfg.get("ai") or {}).get("engine") in (None, "", "none"):
        return {"level": "warn", "text": "Drafting is off: no AI is connected. You can still save roles and apply with the manual kit.",
                "action": "Connect AI", "href": "/setup/ai"}
    boards = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1") or 0
    manual = db.scalar("SELECT COUNT(*) FROM jobs WHERE manual=1") or 0
    if not boards and not manual:
        return {"level": "warn", "text": "Choose where to look: no employer or board is watched yet.",
                "action": "Add employer or a job", "href": "/sources#add"}
    failing = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1 AND failures>=3") or 0
    if boards and failing >= boards:
        return {"level": "bad", "text": "None of your boards could be read, so new roles may be missed.",
                "action": "Open careers pages", "href": "/jobs/watchlist"}
    return None
