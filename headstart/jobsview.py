"""Jobs: the list of roles with New, Saved, Snoozed and Archived views, one reason and one honest state per row,
and the reversible actions on a role (save, snooze with a date, archive, undo).

New       roles still in play that you have not saved, snoozed or archived (found, scored, drafted, approved)
Saved     roles you saved to come back to, until you apply, archive or skip them
Snoozed   roles hidden until a date you chose; they come back to New (or Saved) on that date
Archived  roles you archived or skipped, low-fit roles, and postings that closed. Undo puts a role back as it was.
Applied roles live in Applications (/applications); filtered-out roles stay out of every view.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from . import db, truth
from .config import Config
from .util import now_iso

ACTIVE = ("new", "ready", "approved", "filled")
ARCHIVED = ("skipped", "closed", "low_fit")
VIEWS = {"new": "New", "saved": "Saved", "snoozed": "Snoozed", "archived": "Archived"}
FILTERS = {"fit": "Fit 75+", "remote": "Remote", "pay": "Pay stated", "ready": "Packet ready"}


def _where(view: str, now: str) -> tuple[str, list]:
    if view == "saved":
        return (f"saved_at IS NOT NULL AND archived_at IS NULL AND status IN ({','.join('?' * len(ACTIVE))}) "
                "AND (snooze_until IS NULL OR snooze_until<=?)", [*ACTIVE, now])
    if view == "snoozed":
        return ("archived_at IS NULL AND snooze_until>? AND status NOT IN ('applied','filtered')", [now])
    if view == "archived":
        return (f"(archived_at IS NOT NULL OR status IN ({','.join('?' * len(ARCHIVED))})) AND status<>'applied'",
                list(ARCHIVED))
    return (f"saved_at IS NULL AND archived_at IS NULL AND status IN ({','.join('?' * len(ACTIVE))}) "
            "AND (snooze_until IS NULL OR snooze_until<=?)", [*ACTIVE, now])


def counts() -> dict:
    now = now_iso()
    out = {}
    for v in VIEWS:
        w, a = _where(v, now)
        out[v] = db.scalar(f"SELECT COUNT(*) FROM jobs WHERE {w}", a) or 0
    return out


def listing(cfg: Config, view: str = "new", q: str = "", filters: tuple[str, ...] = (), limit: int = 200) -> list[dict]:
    view = view if view in VIEWS else "new"
    w, args = _where(view, now_iso())
    if q.strip():
        like = f"%{q.strip()}%"
        w += " AND (title LIKE ? OR company LIKE ? OR location LIKE ?)"
        args += [like, like, like]
    if "fit" in filters:
        w += " AND fit_score>=75"
    if "remote" in filters:
        w += " AND (remote=1 OR lower(coalesce(workplace,'')) LIKE '%remote%' OR lower(coalesce(location,'')) LIKE '%remote%')"
    if "pay" in filters:
        w += " AND (comp_max IS NOT NULL OR coalesce(comp,'')<>'')"
    if "ready" in filters:
        w += " AND status='ready'"
    order = {"archived": "coalesce(archived_at, outcome_at, scored_at, first_seen_at) DESC, id DESC",
             "saved": "saved_at DESC, id DESC", "snoozed": "snooze_until, id"}.get(
        view, "CASE status WHEN 'ready' THEN 0 WHEN 'approved' THEN 1 WHEN 'filled' THEN 1 ELSE 2 END, "
              "coalesce(fit_score, 0) DESC, coalesce(fresh_at, first_seen_at) DESC, id DESC")
    rows = db.q(f"SELECT * FROM jobs WHERE {w} ORDER BY {order} LIMIT ?", (*args, limit))
    engine_on = (cfg.get("ai") or {}).get("engine") not in (None, "", "none")
    for j in rows:
        j["reason"] = reason(j)
        j["row_state"], j["row_class"] = state(j, cfg, engine_on)
    return rows


def reason(job: dict) -> str:
    """One concise reason the role surfaced."""
    fit = job.get("fit") or {}
    if fit.get("one_line"):
        return fit["one_line"]
    rule = job.get("rule") or {}
    if job.get("manual") or rule.get("reason") == "added by you":
        return "You added this role"
    if job.get("area"):
        return f"Matches your search for {job['area']}"
    if rule.get("reason"):
        return str(rule["reason"])[:120]
    return "Matches your search"


def state(job: dict, cfg: Config, engine_on: bool = True) -> tuple[str, str]:
    """The row's status text and class, worded as in the design brief's state table."""
    st, stage = job.get("status"), job.get("stage")
    if job.get("archived_at") or st in ARCHIVED:
        label = {"skipped": "Skipped", "closed": "Posting closed", "low_fit": "Low fit"}.get(st, "Archived")
        if job.get("skip_reason") and st in ("skipped", "low_fit"):
            label += f": {job['skip_reason']}"
        return label, ""
    if job.get("snooze_until") and job["snooze_until"] > now_iso():
        return f"Snoozed until {local_date(job['snooze_until'])}", ""
    if st == "ready":
        p = db.latest_packet(job["id"])
        n = len(truth.blocking((p or {}).get("truth"))) if p else 0
        if n:
            return ("One claim needs your check" if n == 1 else f"{n} claims need your check"), "bad"
        if p and not truth.gate(p):
            return f"Version {p['version']} can be reviewed and approved", "go"
        return f"Packet v{p['version'] if p else '?'} needs review", "go"
    if st in ("approved", "filled"):
        from .today import annotate_submit
        j = annotate_submit(dict(job), cfg)
        return j["row_state"][:1].upper() + j["row_state"][1:], j["row_class"]
    if stage == "error":
        return "Draft paused: " + (job.get("error") or "needs a retry"), "bad"
    if stage in ("scoring", "drafting") and not engine_on:
        return "Drafting is off: read the posting, or connect AI", ""
    if stage in ("triage", "scoring"):
        return "Checking fit", ""
    if stage in ("drafting", "checking facts", "rendering"):
        return "Draft queued" if stage == "drafting" else "Building the packet", ""
    if stage == "waiting for career bank":
        return "Waiting for your career bank", "bad"
    if stage == "scored" or st == "new":
        loc = ((job.get("fit") or {}).get("location") or {}).get("verdict")
        if loc == "maybe":
            return "Location needs a check", "bad"
        if not engine_on:
            return "Drafting is off: use the manual kit", ""
        return "Scored: draft on request", ""
    return (st or "").replace("_", " ").capitalize(), ""


def local_date(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso).astimezone()
    except ValueError:
        return iso[:10]
    return f"{dt:%a %b} {dt.day}"


# ---- reversible actions ----------------------------------------------------------------------------------------

def save(job_id: int, on: bool = True) -> None:
    db.update("jobs", job_id, {"saved_at": now_iso() if on else None})
    db.event(job_id, "saved" if on else "unsaved")


def archive(job_id: int) -> None:
    j = db.job(job_id)
    if not j or j.get("archived_at"):
        return
    db.update("jobs", job_id, {"archived_at": now_iso(), "prev_status": j["status"]})
    db.event(job_id, "archived")


def skip(job_id: int, reason: str) -> None:
    """Skip a role, remembering where it was so Undo can put it back."""
    j = db.job(job_id)
    if j and j["status"] != "skipped":
        db.update("jobs", job_id, {"prev_status": j["status"]})
    db.set_status(job_id, "skipped", skip_reason=reason or "skipped by you", stage=None)


def restore(job_id: int) -> str:
    """Undo archive or skip: the role goes back to the state it had. Returns what happened."""
    j = db.job(job_id)
    if not j:
        return ""
    fields: dict = {"archived_at": None}
    if j["status"] == "skipped":
        back = j.get("prev_status") if j.get("prev_status") in ACTIVE else "new"
        fields.update(status=back, skip_reason=None, stage="scored" if back == "new" and j.get("fit_score") is not None
                      else j.get("stage"))
    fields["prev_status"] = None
    db.update("jobs", job_id, fields)
    db.event(job_id, "restored")
    return "restored"


def snooze(job_id: int, until: str) -> str | None:
    """Hide the role until the start of `until` (YYYY-MM-DD, local). "" wakes it now. Returns the stored time."""
    if not until:
        db.update("jobs", job_id, {"snooze_until": None})
        db.event(job_id, "unsnoozed")
        return None
    day = datetime.strptime(until, "%Y-%m-%d").date()
    if day <= datetime.now().date():
        raise ValueError("Choose a date after today.")
    if day > datetime.now().date() + timedelta(days=366):
        raise ValueError("Choose a date within a year.")
    at_utc = datetime.combine(day, time(7, 0)).astimezone().astimezone(timezone.utc).isoformat(timespec="seconds")
    db.update("jobs", job_id, {"snooze_until": at_utc})
    db.event(job_id, "snoozed", f"until {until}")
    return at_utc


# ---- possible duplicates: suggested, never merged without the person -----------------------------------------

def _norm_title(t: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def duplicates(job: dict) -> list[dict]:
    """Other roles that look like the same posting: same fingerprint, or same employer and title. Pairs the
    person said are different are left out; a role already marked as a repost of this one is not suggested."""
    rows = db.q("SELECT * FROM jobs WHERE id<>? AND status<>'filtered' AND archived_at IS NULL AND "
                "(fingerprint=? OR lower(company)=lower(?)) ORDER BY id", (job["id"], job.get("fingerprint") or "", job["company"]))
    out = []
    for r in rows:
        same = (job.get("fingerprint") and r.get("fingerprint") == job["fingerprint"]) or \
               _norm_title(r["title"]) == _norm_title(job["title"])
        if not same or r["id"] in (job.get("repost_of"), ) or r.get("repost_of") == job["id"]:
            continue
        a, b = sorted((job["id"], r["id"]))
        if db.kv_get(f"notdup:{a}:{b}"):
            continue
        out.append(r)
    return out


def not_duplicate(a: int, b: int) -> None:
    a, b = sorted((a, b))
    db.kv_set(f"notdup:{a}:{b}", {"at": now_iso()})
    db.event(a, "not_duplicate", f"not the same as role {b}")


def merge_into(dup_id: int, keep_id: int) -> None:
    """Keep one role: the other is archived (Undo from Archived) and points at the one kept."""
    archive(dup_id)
    db.event(dup_id, "merged", f"same role as {keep_id}; kept that one")
    db.event(keep_id, "merged", f"role {dup_id} was the same posting and was archived")
