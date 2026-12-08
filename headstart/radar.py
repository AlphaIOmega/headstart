"""Reply Radar: spot replies to applications in a mailbox, and suggest the outcome.

Read-only by construction: the mailbox is opened with EXAMINE (readonly) and bodies are fetched
with BODY.PEEK, so nothing is marked read, moved or sent. Only mail that mentions a company the person
has applied to is looked at further; everything else is dropped without being stored or shown
to the model. Every suggested outcome waits for the person's tap.
"""
from __future__ import annotations

import email
import hashlib
import email.policy
import imaplib
import logging
import re
from datetime import datetime, timedelta
from email.utils import parseaddr, parsedate_to_datetime

from . import db, notify
from .config import Config, load_companies
from .util import age_minutes, clip, html_to_text, iso_in, norm, now_iso, to_iso

log = logging.getLogger(__name__)

# Outcome a confirmed reply sets on the job.
KIND_OUTCOME = {"rejection": "rejected", "interview": "interview", "screen": "screen",
                "assessment": "responded", "offer": "offer", "ghost": "no_response"}
KIND_TEXT = {"rejection": "a rejection", "interview": "an interview request", "screen": "a recruiter screen",
             "assessment": "an assessment to complete", "offer": "an offer", "ack": "an automatic receipt",
             "ghost": "no reply", "recruiter_outreach": "a recruiter pitching another role", "other": "something else"}
ACTIVE = ("approved", "filled", "applied")

_RULES = [
    ("offer", re.compile(r"pleased to (extend|offer)|offer letter|extend(ing)? (you )?an offer|formal offer", re.I)),
    ("rejection", re.compile(
        r"(not|won't|will not) (be )?(moving|move|proceed\w*) forward|decided to (move forward|proceed|pursue|go) with other|"
        r"other candidates (whose|who)|no longer (being )?consider|position has (been|since been) filled|"
        r"not (been )?selected|unable to offer you|regret to inform|decided not to (move|proceed)", re.I)),
    ("assessment", re.compile(r"\b(assessment|take[- ]home|questionnaire|coding challenge|hackerrank|codility|"
                              r"testgorilla|criteria corp|work sample)\b", re.I)),
    ("interview", re.compile(r"(schedule|book|set up|arrange) (a|an|your|some)? ?(time|interview|call|conversation|chat|meeting)|"
                             r"interview (with|for)|next (step|round)|your availability|calendly\.com|goodtime\.io|"
                             r"(panel|onsite|on-site|final) interview", re.I)),
    ("ack", re.compile(r"thank(s| you) for (applying|your application|your interest)|"
                       r"(we('ve| have)|has been) received (your|the) application|application (was |has been )?received|"
                       r"we received your application", re.I)),
]
_SCREEN = re.compile(r"\b(recruiter|talent (acquisition|partner)|phone screen|initial (call|conversation|chat)|"
                     r"intro(ductory)? call)\b", re.I)
ATS_SENDERS = ("greenhouse.io", "greenhouse-mail.io", "lever.co", "hire.lever.co", "ashbyhq.com", "myworkday.com",
               "smartrecruiters.com", "icims.com", "workablemail.com", "workable.com", "bamboohr.com", "rippling.com",
               "jobvite.com", "successfactors.com", "taleo.net")


def rule_kind(subject: str, body: str) -> tuple[str | None, float]:
    text = f"{subject}\n{body}"
    for kind, rx in _RULES:
        if rx.search(text):
            if kind == "interview" and _SCREEN.search(text) and not re.search(r"hiring manager|panel|team", text, re.I):
                return "screen", 0.7
            return kind, 0.8 if kind != "ack" else 0.9
    return None, 0.0


# ---- matching mail to applications ----------------------------------------------

def _company_words(name: str) -> list[str]:
    n = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|technology|labs|group)\b\.?", "", norm(name))
    return [w for w in re.split(r"[^a-z0-9]+", n) if len(w) > 2]


def _domain_of(addr: str) -> str:
    return (parseaddr(addr or "")[1].rpartition("@")[2] or "").lower()


def candidates() -> list[dict]:
    """Applications a reply could be about: in flight, applied in the last 120 days, no final word yet."""
    marks = ",".join("?" * len(ACTIVE))
    return db.q(f"SELECT id, company, title, applied_at, approved_at, outcome FROM jobs WHERE status IN ({marks}) "
                "AND (outcome IS NULL OR outcome IN ('responded','screen','interview')) "
                "AND COALESCE(applied_at, approved_at, first_seen_at) >= ?", [*ACTIVE, iso_in(days=-120)])


def match_jobs(msg: dict, cfg: Config, apps: list[dict] | None = None) -> list[tuple[int, dict]]:
    """[(score, job)] best first. 0 matches = not about any application."""
    apps = candidates() if apps is None else apps
    domains = {norm(c["name"]): (c.get("domain") or "").lower() for c in load_companies(cfg)}
    sender_dom = _domain_of(msg.get("sender", ""))
    hay = norm(f"{msg.get('sender')} {msg.get('subject')} {msg.get('snippet')}")
    out = []
    for j in apps:
        score = 0
        words = _company_words(j["company"])
        dom = domains.get(norm(j["company"]), "")
        if dom and (sender_dom == dom or sender_dom.endswith("." + dom)):
            score += 5
        if words and all(re.search(rf"\b{re.escape(w)}\b", hay) for w in words):
            score += 4
        elif words and re.search(rf"\b{re.escape(words[0])}\b", hay) and len(words[0]) > 4:
            score += 2
        if score:
            title_words = [w for w in re.split(r"[^a-z]+", norm(j["title"])) if len(w) > 3]
            if title_words and sum(w in hay for w in title_words) >= max(1, len(title_words) // 2):
                score += 2
            out.append((score, j))
    out.sort(key=lambda x: -x[0])
    return out


# ---- classify and store ------------------------------------------------------------

def ingest(msg: dict, cfg: Config, engine=None, push: bool = True) -> dict | None:
    """Look at one email. Returns the stored row, or None if it is not about an application."""
    msg_id = msg.get("msg_id") or "local:" + hashlib.sha1(
        f"{msg.get('sender')}|{msg.get('subject')}|{msg.get('received_at')}".encode()).hexdigest()
    if db.scalar("SELECT id FROM emails WHERE msg_id=?", (msg_id,)):
        return None
    matches = match_jobs(msg, cfg)
    if not matches:
        return None
    kind, conf = rule_kind(msg.get("subject") or "", msg.get("snippet") or "")
    job, method = matches[0][1], "rules"
    ambiguous = kind is None or (len(matches) > 1 and matches[1][0] == matches[0][0])
    if ambiguous and engine is not None and cfg["radar"].get("use_ai", True):
        from .prompts_more import RADAR_SCHEMA, radar_prompt
        opts = [m[1] for m in matches[:6]]
        try:
            out = engine.call("radar", radar_prompt(msg, opts), RADAR_SCHEMA,
                              model=cfg["ai"]["models"].get("radar", "haiku"))
            if 1 <= int(out.get("job") or 0) <= len(opts):
                job = opts[int(out["job"]) - 1]
            kind, conf, method = out.get("kind") or kind, float(out.get("confidence") or 0.5), "ai"
        except Exception as e:      # the rules still stand; the user confirms either way
            log.warning("radar AI classification failed: %s", e)
    kind = kind or "other"
    if kind in ("other", "recruiter_outreach") and conf < 0.5 and method == "rules":
        return None
    row = {"msg_id": msg_id, "received_at": msg.get("received_at") or now_iso(), "sender": clip(msg.get("sender") or "", 200),
           "sender_domain": _domain_of(msg.get("sender", "")), "subject": clip(msg.get("subject") or "", 300),
           "snippet": clip(msg.get("snippet") or "", 1500), "job_id": job["id"], "kind": kind, "confidence": conf,
           "method": method, "proposed_outcome": KIND_OUTCOME.get(kind),
           "status": "pending" if KIND_OUTCOME.get(kind) else "logged", "created_at": now_iso()}
    row["id"] = db.insert("emails", row)
    db.event(job["id"], "email", f"{KIND_TEXT.get(kind, kind)}: {row['subject'][:80]}")
    if kind == "ack":
        _stop_followups(job["id"], reason=None)       # received; the follow-up clock keeps running
    if push and row["status"] == "pending":
        notify.send(cfg, f"Reply from {job['company']}", f"Looks like {KIND_TEXT[kind]} for {job['title']}. Tap to confirm.",
                    priority=4 if kind in ("interview", "screen", "offer", "assessment") else 3,
                    tags=["envelope"], click=notify._dash(cfg, "/replies"), kind="reply", job_id=job["id"],
                    key=f"reply:{row['id']}")
    return row


def _stop_followups(job_id: int, reason: str | None) -> None:
    if reason:
        db.update("jobs", job_id, {"follow_up_at": None})
        db.event(job_id, "follow_up_stopped", reason)


def confirm(email_id: int, outcome: str | None = None) -> dict:
    e = db.q1("SELECT * FROM emails WHERE id=?", (email_id,))
    if not e or not e.get("job_id"):
        raise KeyError(email_id)
    outcome = outcome or e.get("proposed_outcome")
    job = db.job(e["job_id"])
    fields = {"outcome": outcome, "outcome_at": now_iso(), "follow_up_at": None}
    if job["status"] in ("approved", "filled"):
        fields.update(status="applied", applied_at=job.get("applied_at") or e.get("received_at") or now_iso())
    db.update("jobs", job["id"], fields)
    db.event(job["id"], f"outcome:{outcome}", "from a reply you confirmed")
    db.x("UPDATE emails SET status='confirmed', proposed_outcome=? WHERE id=?", (outcome, email_id))
    if outcome == "interview":
        db.enqueue("prep", job["id"], priority=150)
    return db.job(job["id"])


def dismiss(email_id: int) -> None:
    db.x("UPDATE emails SET status='dismissed' WHERE id=?", (email_id,))


def reassign(email_id: int, job_id: int) -> None:
    db.x("UPDATE emails SET job_id=? WHERE id=?", (job_id, email_id))


def pending() -> list[dict]:
    rows = db.q("SELECT e.*, j.company, j.title FROM emails e JOIN jobs j ON j.id=e.job_id "
                "WHERE e.status='pending' ORDER BY e.received_at DESC")
    for r in rows:
        r["kind_text"] = KIND_TEXT.get(r["kind"], r["kind"])
    return rows


def for_job(job_id: int) -> list[dict]:
    return db.q("SELECT * FROM emails WHERE job_id=? ORDER BY received_at", (job_id,))


def paste(text: str, cfg: Config, engine=None) -> dict | None:
    """An email the person pasted in by hand (no mailbox connected, or a reply in another account)."""
    text = (text or "").strip()
    sender = re.search(r"^from:\s*(.+)$", text, re.I | re.M)
    subject = re.search(r"^subject:\s*(.+)$", text, re.I | re.M)
    body = re.sub(r"^(from|to|subject|date|cc):.*$", "", text, flags=re.I | re.M).strip()
    msg = {"msg_id": f"pasted:{now_iso()}", "sender": sender.group(1).strip() if sender else "",
           "subject": subject.group(1).strip() if subject else body.split("\n", 1)[0][:120],
           "snippet": body[:4000], "received_at": now_iso()}
    return ingest(msg, cfg, engine, push=False)


# ---- ghosting -----------------------------------------------------------------------

def find_ghosts(cfg: Config) -> int:
    """Applications with no human reply for a long time: suggest closing them as 'no response'."""
    days = int(cfg["tracking"].get("ghost_days", 30))
    rows = db.q("SELECT * FROM jobs WHERE status='applied' AND outcome IS NULL AND applied_at<=?",
                (iso_in(days=-days),))
    n = 0
    for j in rows:
        if db.scalar("SELECT id FROM emails WHERE job_id=? AND kind NOT IN ('ack') AND status<>'dismissed'", (j["id"],)):
            continue
        closed = j.get("posting_closed_at")
        if not closed and (age_minutes(j["applied_at"]) or 0) < (days + 15) * 1440:
            continue
        mid = f"ghost:{j['id']}"
        if db.scalar("SELECT id FROM emails WHERE msg_id=?", (mid,)):
            continue
        why = (f"No reply in {int((age_minutes(j['applied_at']) or 0) // 1440)} days"
               + (", and the posting has been taken down" if closed else ""))
        db.insert("emails", {"msg_id": mid, "received_at": now_iso(), "sender": "Headstart", "subject": why,
                             "snippet": "Mark it as no response? Follow-up reminders stop either way once you decide.",
                             "job_id": j["id"], "kind": "ghost", "confidence": 0.6, "method": "rules",
                             "proposed_outcome": "no_response", "status": "pending", "created_at": now_iso()})
        n += 1
    return n


# ---- the mailbox --------------------------------------------------------------------

def _text(m: email.message.EmailMessage) -> str:
    try:
        part = m.get_body(preferencelist=("plain", "html"))
        if part is None:
            return ""
        content = part.get_content()
        return html_to_text(content) if part.get_content_type() == "text/html" else content
    except Exception:
        return ""


def parse_message(raw: bytes) -> dict:
    m = email.message_from_bytes(raw, policy=email.policy.default)
    when = None
    try:
        when = to_iso(parsedate_to_datetime(m.get("Date"))) if m.get("Date") else None
    except (TypeError, ValueError):
        pass
    return {"msg_id": (m.get("Message-ID") or "").strip() or None, "sender": str(m.get("From") or ""),
            "subject": str(m.get("Subject") or ""), "snippet": clip(re.sub(r"\s+", " ", _text(m)), 4000),
            "received_at": when or now_iso()}


def fetch(cfg: Config, limit: int = 200) -> list[dict]:
    """Recent messages from the configured mailbox, read-only. Raises on login or network errors."""
    ic = cfg["radar"]["imap"]
    if not (ic.get("user") and ic.get("password")):
        raise RuntimeError("radar.imap.user and radar.imap.password are not set in config/config.yaml")
    since = (datetime.now() - timedelta(days=int(cfg["radar"].get("lookback_days", 21)))).strftime("%d-%b-%Y")
    seen = db.kv_get("radar_seen_uids") or []
    out, new_seen = [], []
    with imaplib.IMAP4_SSL(ic.get("host") or "imap.gmail.com", int(ic.get("port") or 993), timeout=30) as M:
        M.login(ic["user"], ic["password"])
        typ, _ = M.select(f'"{ic.get("folder") or "INBOX"}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"could not open folder {ic.get('folder')}")
        typ, data = M.uid("search", None, "SINCE", since)
        uids = (data[0] or b"").split()[-limit:] if typ == "OK" else []
        for uid in uids:
            u = uid.decode()
            new_seen.append(u)
            if u in seen:
                continue
            typ, parts = M.uid("fetch", uid, "(RFC822.SIZE BODY.PEEK[])")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            if len(parts[0][1]) > 2_000_000:
                continue
            out.append(parse_message(parts[0][1]))
    db.kv_set("radar_seen_uids", new_seen[-2000:])
    return out


def poll(cfg: Config, engine=None) -> dict:
    """One pass: fetch, keep what concerns an application, classify. Never raises."""
    result = {"fetched": 0, "stored": 0, "error": None, "at": now_iso()}
    try:
        msgs = fetch(cfg)
        result["fetched"] = len(msgs)
        for m in msgs:
            if ingest(m, cfg, engine):
                result["stored"] += 1
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"[:200]
        log.warning("radar poll failed: %s", e)
        if "auth" in str(e).lower() or "login" in str(e).lower():
            notify.system_alert(cfg, "Reply Radar could not sign in to the mailbox. Check radar.imap in config.yaml "
                                     "(Gmail needs an app password).", key="radar-login", cooldown_hours=24)
    db.kv_set("radar_last", result)
    return result
