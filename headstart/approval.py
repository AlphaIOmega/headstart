"""Approval of one exact packet revision, and the one check that allows a prefill.

Verification (truth.gate) says a packet's lines passed the fact check. Approval is a separate, explicit
decision by the candidate: "this version, with these words, these answers, these details, going to this
application link". It is stored as a record in the `approvals` table, bound to the job, the packet id and a
content revision. Nothing about the job's status grants permission to prefill; only a record whose revision
still matches what would be sent today does.

The revision is deterministic: a SHA-256 over digests of every input that reaches a form or a file.

  packet       the packet id and version number
  resume       everything printed on the resume: headline, summary, skills, bullets, and the career-bank
               details the renderer prints itself (name, contact line, job titles, employers, dates,
               education, portfolio link)
  letter       the cover letter paragraphs and the company and role it is addressed to
  sources      for every line, the career-bank ids it cites and the text of those entries (the evidence)
  answers      the custom-question answers the filler is allowed to type (checked, unflagged, not left
               for the candidate)
  fields       the contact details and standard answers the filler types (name, email, phone, location,
               links, work authorization, sponsorship, salary, start date, relocation, how you heard)
  destination  the application link the filler opens
  upload       the preferred upload format (PDF or DOCX)

Not covered on purpose: the candidate's own line confirmations (stored with the record for audit, but a
confirmation cannot change what is sent), file bytes (rebuilt from the inputs above; render.ensure_rendered
rebuilds them whenever those inputs change) and the letter's date line (it follows the calendar).

Changing any covered input after approval (a new version, an edit, a new or changed answer, a career-bank
edit to a cited entry, a settings change to a typed field, a new application link) makes the record stale:
the candidate sees what changed and approves the new revision before anything can be prefilled again.

Contact details and standard answers are stored only as a digest in the record; the record keeps the
approved resume, letter and answer text so the exact approved wording survives later edits.
"""
from __future__ import annotations

import hashlib
import json

from . import bank, db, truth
from .config import Config, load_profile
from .util import now_iso

SCHEMA_VERSION = 1

# What each digest stands for, in the words the candidate sees when it changes.
SECTION_TEXT = {
    "packet": "a newer version was drafted",
    "resume": "the resume text or the details printed on it",
    "letter": "the cover letter",
    "sources": "the career-bank entries the packet cites",
    "answers": "the form answers Headstart would type",
    "fields": "your contact details or standard answers",
    "destination": "the application link",
    "upload": "the upload file format",
}


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
                          .encode("utf-8")).hexdigest()


def allowed_answers(packet: dict | None) -> dict:
    """The answers the filler may type: rule-checked, unflagged and not left for the candidate."""
    out = {}
    for qid, a in ((packet or {}).get("answers") or {}).items():
        if a.get("answer") and not a.get("needs_user") and a.get("checked") and not a.get("flags"):
            out[qid] = {"label": a.get("label", ""), "answer": a["answer"]}
    return out


def _sources(packet: dict, profile: dict) -> list:
    idx = bank.index(profile)
    return [[i["key"], [[s, idx.get(s)] for s in i.get("source_ids") or []]] for i in truth.packet_items(packet)]


def snapshot(job: dict, packet: dict, cfg: Config, profile: dict | None = None) -> dict:
    """What would be approved (or sent) for this packet right now: digests, revision and the approved text."""
    from . import render
    from .apply import filler
    profile = profile if profile is not None else load_profile(cfg)
    view = render.inputs(packet, job, profile, cfg)
    data = filler.build_data(job, packet, cfg, profile=profile)
    fields = {k: v for k, v in data.items() if k not in ("resume_file", "cover_file", "answers", "cover_text")}
    answers = allowed_answers(packet)
    destination = filler.apply_url(job)
    digests = {
        "packet": _digest([packet["id"], packet["version"]]),
        "resume": _digest({k: v for k, v in view.items() if k not in ("letter", "company", "role")}),
        "letter": _digest([view.get("letter"), view.get("company"), view.get("role")]),
        "sources": _digest(_sources(packet, profile)),
        "answers": _digest(answers),
        "fields": _digest(fields),
        "destination": _digest(destination),
        "upload": _digest(str((cfg.get("apply") or {}).get("upload_format", "pdf"))),
    }
    return {"revision": _digest({"schema": SCHEMA_VERSION, **digests}), "digests": digests,
            "destination": destination, "answers": answers,
            "resume": packet.get("resume") or {}, "letter": packet.get("letter") or {}}


def short(revision: str | None) -> str:
    return (revision or "")[:8]


def latest_record(job_id: int) -> dict | None:
    return db.q1("SELECT * FROM approvals WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,))


def record(job: dict, packet: dict, snap: dict) -> int:
    """Store the candidate's approval of this exact revision. The approve route is the only caller."""
    t = packet.get("truth") or {}
    payload = {"schema": SCHEMA_VERSION, "digests": snap["digests"], "resume": snap["resume"],
               "letter": snap["letter"], "answers": snap["answers"],
               "confirmations": t.get("user") or {}, "verified_at": t.get("checked_at")}
    approval_id = db.insert("approvals", {
        "job_id": job["id"], "packet_id": packet["id"], "version": packet["version"],
        "revision": snap["revision"], "payload": payload, "destination": snap["destination"],
        "created_at": now_iso()})
    db.event(job["id"], "approval", f"version {packet['version']}, revision {short(snap['revision'])}")
    return approval_id


def state(job: dict, packet: dict | None, cfg: Config, snap: dict | None = None,
          profile: dict | None = None) -> dict:
    """Where approval stands for the latest packet of a job.

    kind: "none"    nothing approved yet
          "current" the latest approval matches this packet as it reads now; prefill is allowed
          "stale"   an approval exists for an earlier version, or this version changed since
          "legacy"  the job was approved before approvals were tied to a revision (Headstart 0.4 or older)
    """
    rec = latest_record(job["id"])
    out = {"kind": "none", "record": rec, "changed": [], "revision": None, "approved_version": None,
           "approved_at": None, "message": ""}
    if packet is not None:
        snap = snap or snapshot(job, packet, cfg, profile)
        out["revision"] = snap["revision"]
    if rec:
        out.update(approved_version=rec["version"], approved_at=rec["created_at"])
    if packet is None:
        return out
    if rec and rec["packet_id"] == packet["id"] and rec["revision"] == snap["revision"]:
        out["kind"] = "current"
        out["message"] = f"You approved version {packet['version']}."
        return out
    if rec:
        out["kind"] = "stale"
        before = (rec.get("payload") or {}).get("digests") or {}
        out["changed"] = [k for k, v in snap["digests"].items() if before.get(k) != v]
        if rec["packet_id"] != packet["id"]:
            out["message"] = (f"You approved version {rec['version']}. Version {packet['version']} is newer: "
                              f"review it and approve version {packet['version']} before prefilling.")
        else:
            what = "; ".join(SECTION_TEXT.get(k, k) for k in out["changed"] if k != "packet") or "its content"
            out["message"] = (f"Version {packet['version']} changed after you approved it ({what}). "
                              f"Review it and approve version {packet['version']} again before prefilling.")
        return out
    if job.get("status") in ("approved", "filled"):
        out["kind"] = "legacy"
        out["message"] = ("This role was approved before Headstart tied approval to an exact version. "
                          f"Review version {packet['version']} and approve it again before prefilling. "
                          "Your files and the manual apply kit still work.")
    return out


def authorize(job_id: int, cfg: Config) -> dict:
    """THE prefill check. Returns {"ok", "reasons", "job", "packet", "snapshot", "data"}.

    Prefill may run only when (1) the latest packet passes the verify gate as it reads now, (2) the
    candidate's latest approval is for that packet and its revision equals what would be sent now, and
    (3) the job is still waiting to be submitted. `data` is what the filler types, built from the same inputs
    the revision was computed from."""
    from .apply import filler
    job = db.job(job_id)
    packet = db.latest_packet(job_id) if job else None
    out = {"ok": False, "reasons": [], "job": job, "packet": packet, "snapshot": None, "data": None}
    if not job or not packet:
        out["reasons"].append("there is no packet yet")
        return out
    reasons = truth.gate(packet)
    profile = load_profile(cfg)
    snap = snapshot(job, packet, cfg, profile)
    st = state(job, packet, cfg, snap=snap, profile=profile)
    if st["kind"] != "current":
        reasons.append(st["message"] or f"version {packet['version']} has not been approved")
    if job["status"] not in ("approved", "filled"):
        reasons.append("this role is not waiting to be submitted" if job["status"] == "applied"
                       else "the packet has not been approved")
    out.update(reasons=reasons, snapshot=snap, ok=not reasons)
    if not reasons:
        out["data"] = filler.build_data(job, packet, cfg, profile=profile)
    return out

