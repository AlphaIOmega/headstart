"""One timeline for an application (WP2): what you did and confirmed, in order, then what is next.

Only things a person did or confirmed are stated as facts: approving a version, confirming the submission,
confirming a reply, recording an outcome, scheduling an interview, saving a debrief, sending a follow-up. A site's
confirmation page or a provider response is never shown as a submission. Future items (the next interview, the
next follow-up) come last, marked as next.
"""
from __future__ import annotations

from . import db, interviews, radar
from .config import Config
from .util import now_iso

FACTS = {"approval": "You approved", "confirmed_applied": "You confirmed you submitted",
         "followed_up": "You sent a follow-up", "follow_up_snoozed": "Follow-up reminder moved",
         "follow_up_stopped": "Follow-ups stopped", "debrief": "Debrief saved", "answers_used": "You recorded answers used",
         "confirmation_suggested": "The site appeared to show a confirmation (not a submission until you confirm)"}


def build(job: dict, cfg: Config) -> dict:
    now = now_iso()
    past: list[dict] = []
    past.append({"at": job.get("first_seen_at"), "what": "Added by you" if job.get("manual") else "Found", "kind": "found"})
    for e in db.events(job["id"]):
        k = e["kind"]
        if k in FACTS:
            what = FACTS[k] + (f": {e['detail']}" if e.get("detail") and k in ("approval", "followed_up", "debrief") else "")
            past.append({"at": e["ts"], "what": what, "kind": k})
        elif k.startswith("outcome:"):
            what = "Outcome recorded: " + k.split(":", 1)[1].replace("_", " ")
            if e.get("detail"):
                what += f" ({e['detail']})"
            past.append({"at": e["ts"], "what": what, "kind": "outcome"})
    if job.get("applied_at") and not any(p["kind"] == "confirmed_applied" for p in past):
        past.append({"at": job["applied_at"], "what": "Applied (recorded before 0.5)", "kind": "applied"})
    for m in radar.for_job(job["id"]):
        if m.get("status") == "confirmed":
            past.append({"at": m.get("received_at"), "kind": "reply",
                         "what": "Reply you confirmed: " + radar.KIND_TEXT.get(m.get("kind"), (m.get("proposed_outcome") or "a reply").replace("_", " "))
                                 + (f" · “{m['subject']}”" if m.get("subject") else "")})
    upcoming = []
    for i in interviews.for_job(job["id"]):
        item = {"at": i["starts_at"], "kind": "interview", "id": i["id"],
                "what": f"{interviews.KIND_TEXT.get(i.get('kind'), 'Interview')}"
                        + (f" with {i['with_whom']}" if i.get("with_whom") else "")
                        + (f" ({i['tz']} time)" if i.get("tz") else ""),
                "debrief": bool(i.get("debrief")), "href": f"/job/{job['id']}/prep#iv{i['id']}"}
        (upcoming if i["starts_at"] > now else past).append(item)
    if job.get("follow_up_at") and job["status"] == "applied" and not job.get("outcome"):
        upcoming.append({"at": job["follow_up_at"], "kind": "followup", "href": f"/job/{job['id']}#followup",
                         "what": "Follow-up due" if job["follow_up_at"] <= now else "Next follow-up"})
    past = sorted([p for p in past if p.get("at")], key=lambda p: p["at"])
    upcoming.sort(key=lambda p: p["at"])
    return {"past": past, "next": upcoming}
