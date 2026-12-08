"""Push notifications through ntfy.

Anyone who knows an ntfy.sh topic name can read it, so pushes carry only what is
already public on the posting (company, title, location, age, pay) plus a fit score.
Links go to the dashboard, which asks for a password.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import httpx

from . import db
from .config import Config
from .util import age_minutes, clip, humanize_minutes, iso_in, money, now_iso, parse_dt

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


# ---- the outbox ------------------------------------------------------------------------------------------------
#
# Every alert is one row in `outbox` with a unique logical key ("found:12", "ready:packet:40", "digest:2026-12-08"),
# so however many code paths or processes ask, the event is queued once. A delivery loop of its own
# (Deliverer, started with the worker lanes) sends due rows: a scan or a dashboard request never waits on ntfy.
#
#   queued     waiting for its due time
#   sending    claimed by one deliverer until lease_until (a crash leaves it to be reclaimed after that)
#   sent       ntfy accepted it (sent_at is that moment). Acceptance is all Headstart can know: it does not mean
#              the phone showed it. ntfy has no idempotency key, so a message accepted while the reply was lost
#              (a timeout after sending, or a crash mid-send) may arrive twice when it is retried.
#   failed     ntfy refused it (a permanent configuration error: wrong topic, bad token, too large) or it was
#              retried MAX_ATTEMPTS times
#   disabled   phone notifications are off (no topic); recorded so the history is honest, never sent later
#
# Transient failures (no connection, 429, 5xx) are retried with exponential backoff and jitter, or after the
# provider's Retry-After, within MAX_RETRY_WAIT.

MAX_ATTEMPTS = 6
LEASE_SECONDS = 60
MAX_RETRY_WAIT = 3600


class Transient(Exception):
    def __init__(self, msg: str, retry_after: float | None = None, ambiguous: bool = False):
        super().__init__(msg)
        self.retry_after, self.ambiguous = retry_after, ambiguous


class Permanent(Exception):
    pass


def _owner() -> str:
    import os
    import socket
    return f"{socket.gethostname()}:{os.getpid()}"


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(parsedate_to_datetime(value).tzinfo)).total_seconds())
    except Exception:
        return None


def _post(cfg: Config, payload: dict) -> None:
    """One HTTP attempt. Raises Transient (worth retrying; ambiguous if the message may already be accepted)
    or Permanent (the provider refused it). Returns only when the provider accepted the message."""
    nc = cfg["notify"]["ntfy"]
    headers = {"Authorization": f"Bearer {nc['token']}"} if nc.get("token") else {}
    try:
        r = httpx.post(nc.get("server") or "https://ntfy.sh", json=payload, headers=headers,
                       timeout=httpx.Timeout(10.0, connect=5.0))
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
        raise Transient(f"could not reach ntfy ({type(e).__name__})")
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError, httpx.ReadError) as e:
        raise Transient(f"no reply from ntfy after sending ({type(e).__name__}); it may have arrived", ambiguous=True)
    except httpx.HTTPError as e:
        raise Transient(f"ntfy request failed ({type(e).__name__})")
    if r.status_code == 429 or r.status_code >= 500:
        raise Transient(f"ntfy said {r.status_code}", retry_after=_retry_after(r.headers.get("retry-after")))
    if r.status_code >= 400:
        raise Permanent(f"ntfy refused the message ({r.status_code}): check the topic and token in Settings → Your phone")


def _backoff(attempts: int, retry_after: float | None) -> float:
    import random
    if retry_after is not None:
        return min(MAX_RETRY_WAIT, max(5.0, retry_after))
    return min(MAX_RETRY_WAIT, 30.0 * 2 ** max(0, attempts - 1)) * random.uniform(0.75, 1.25)


def enqueue(cfg: Config, key: str, title: str, message: str, priority: int = 3, tags: list[str] | None = None,
            click: str | None = None, actions: list[dict] | None = None, kind: str = "system",
            job_id: int | None = None) -> int | None:
    """Queue one logical alert. Returns its outbox id, or None if this key was already queued (by anyone)."""
    topic = cfg["notify"]["ntfy"].get("topic") or ""
    now = now_iso()
    oid = db.insert_new("outbox", {"key": key, "kind": kind, "job_id": job_id, "title": clip(title, 200),
                                   "message": clip(message, 1500), "priority": priority, "tags": tags or [],
                                   "click": click, "actions": (actions or [])[:3],
                                   "status": "queued" if topic else "disabled", "due_at": now, "created_at": now})
    if oid is None:
        return None
    nid = db.insert("notifications", {"ts": now, "kind": kind, "job_id": job_id, "title": title, "message": message,
                                      "priority": priority, "delivered": 0, "state": "queued" if topic else "disabled",
                                      "error": None if topic else "no ntfy topic configured"})
    db.update("outbox", oid, {"notification_id": nid})
    return oid


def _claim(oid: int, owner: str) -> dict | None:
    now = now_iso()
    lease = iso_in(minutes=LEASE_SECONDS / 60)
    n = db.changed("UPDATE outbox SET status='sending', owner=?, lease_until=?, attempts=attempts+1 WHERE id=? AND "
                   "((status='queued' AND due_at<=?) OR (status='sending' AND lease_until<?))",
                   (owner, lease, oid, now, now))
    return db.q1("SELECT * FROM outbox WHERE id=?", (oid,)) if n == 1 else None


def _settle(row: dict, owner: str, fields: dict, history: dict) -> None:
    """Record a delivery result, only if this deliverer still holds the row (its lease was not taken over)."""
    sets = ", ".join(f"{k}=?" for k in fields)
    if db.changed(f"UPDATE outbox SET {sets}, owner=NULL, lease_until=NULL WHERE id=? AND owner=? AND status='sending'",
                  [*fields.values(), row["id"], owner]) == 1 and row.get("notification_id"):
        db.update("notifications", row["notification_id"], history)


def deliver(cfg: Config, row: dict, owner: str) -> str:
    """Send one claimed row; returns its new status."""
    nc = cfg["notify"]["ntfy"]
    if not nc.get("topic"):
        _settle(row, owner, {"status": "disabled", "last_error": "no ntfy topic configured"},
                {"state": "disabled", "error": "no ntfy topic configured"})
        return "disabled"
    priority = row["priority"] or 3
    if in_quiet_hours(cfg):
        urgent_ok = (cfg["notify"].get("quiet_hours") or {}).get("urgent_breaks_through", True)
        if not (priority >= 5 and urgent_ok):
            priority = 1        # delivered silently; still there in the morning
    payload: dict = {"topic": nc["topic"], "title": row["title"], "message": row["message"], "priority": priority}
    for k in ("tags", "click", "actions"):
        if row.get(k):
            payload[k] = row[k]
    retried = row["attempts"] > 1 or row.get("error_class") in ("ambiguous", "interrupted")
    try:
        _post(cfg, payload)
    except Permanent as e:
        _settle(row, owner, {"status": "failed", "last_error": str(e)[:300], "error_class": "rejected"},
                {"state": "failed", "error": str(e)[:200]})
        log.error("ntfy refused an alert (%s): %s", row["kind"], e)
        return "failed"
    except Transient as e:
        cls = "ambiguous" if e.ambiguous else "transient"
        if row["attempts"] >= MAX_ATTEMPTS:
            _settle(row, owner, {"status": "failed", "last_error": f"gave up after {row['attempts']} tries: {e}"[:300],
                                 "error_class": cls},
                    {"state": "failed", "error": f"gave up after {row['attempts']} tries: {e}"[:200]})
            log.error("ntfy alert given up (%s): %s", row["kind"], e)
            return "failed"
        due = iso_in(minutes=_backoff(row["attempts"], e.retry_after) / 60)
        _settle(row, owner, {"status": "queued", "due_at": due,
                             "last_error": str(e)[:300], "error_class": cls},
                {"state": "retrying", "error": f"retrying: {e}"[:200]})
        log.warning("ntfy alert will be retried (%s, try %d): %s", row["kind"], row["attempts"], e)
        return "queued"
    sent = now_iso()                    # the provider accepted it: the only delivery fact Headstart has
    _settle(row, owner, {"status": "sent", "sent_at": sent, "last_error": None},
            {"state": "sent", "delivered": 1, "sent_at": sent,
             "error": "accepted after a retry; it may have arrived twice" if retried else None})
    return "sent"


def deliver_due(cfg: Config, owner: str | None = None, limit: int = 20) -> dict:
    """Send what is due now (and rows whose deliverer died mid-send). Returns counts by result."""
    owner = owner or _owner()
    now = now_iso()
    out: dict = {}
    ids = [r["id"] for r in db.q("SELECT id FROM outbox WHERE (status='queued' AND due_at<=?) OR "
                                  "(status='sending' AND lease_until<?) ORDER BY priority DESC, id LIMIT ?",
                                  (now, now, limit))]
    for oid in ids:
        row = _claim(oid, owner)
        if not row:
            continue                    # another deliverer took it
        status = deliver(cfg, row, owner)
        out[status] = out.get(status, 0) + 1
    return out


def outbox_health() -> dict:
    """Honest counters for the dashboard: what is waiting, how old the oldest is, what failed recently."""
    day = iso_in(days=-1)
    rows = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM outbox WHERE created_at>=? "
                                              "OR status IN ('queued','sending') GROUP BY status", (day,))}
    oldest = db.scalar("SELECT MIN(created_at) FROM outbox WHERE status IN ('queued','sending')")
    last_fail = db.q1("SELECT last_error, error_class FROM outbox WHERE status='failed' ORDER BY id DESC LIMIT 1")
    return {"waiting": rows.get("queued", 0) + rows.get("sending", 0), "sent": rows.get("sent", 0),
            "failed": rows.get("failed", 0), "disabled": rows.get("disabled", 0),
            "oldest_minutes": age_minutes(oldest) if oldest else None, "last_failure": last_fail}


class Deliverer:
    """The delivery loop: its own thread, so a slow or failing ntfy never holds up scans, AI work or the page."""

    def __init__(self, cfg: Config):
        import threading
        self.cfg, self.owner = cfg, _owner()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="hs-notify", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                busy = bool(deliver_due(self.cfg, self.owner))
            except Exception:
                log.exception("alert delivery loop error")
                busy = False
            self._stop.wait(0.2 if busy else 2.0)


def send(cfg: Config, title: str, message: str, priority: int = 3, tags: list[str] | None = None,
         click: str | None = None, actions: list[dict] | None = None, kind: str = "system",
         job_id: int | None = None, key: str | None = None, now: bool = False) -> bool:
    """Queue an alert under `key` (a fresh one if not given). With now=True, also try to deliver it in this thread
    (the notification test, and the watchdog that runs when Headstart itself is stopped); returns whether ntfy
    accepted it. Otherwise returns whether a new alert was queued for delivery."""
    import uuid
    key = key or f"{kind}:{job_id or ''}:{uuid.uuid4().hex[:16]}"
    oid = enqueue(cfg, key, title, message, priority, tags, click, actions, kind, job_id)
    if oid is None or not (cfg["notify"]["ntfy"].get("topic") or ""):
        return False
    if not now:
        return True
    owner = _owner()
    row = _claim(oid, owner)
    return bool(row) and deliver(cfg, row, owner) == "sent"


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
              click=_dash(cfg, f"/job/{job['id']}"), actions=actions, kind="found", job_id=job["id"],
              key=f"found:{job['id']}")
    db.event(job["id"], "pushed", "urgent" if urgent else ("core" if core else "adjacent"))
    return ok


def packet_ready(job: dict, cfg: Config, blocking: int = 0, packet_id: int | None = None) -> bool:
    """Once per packet version: the logical key is the packet, so a re-run of the same stage never re-alerts."""
    if packet_id is None:
        packet_id = (db.latest_packet(job["id"]) or {}).get("id")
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
                kind="ready", job_id=job["id"], key=f"ready:packet:{packet_id}")


def backlog_digest(jobs: list[dict], cfg: Config) -> bool:
    if not jobs:
        return False
    lines = [f"{j['title']} · {j['company']}" for j in jobs[:6]]
    if len(jobs) > 6:
        lines.append(f"and {len(jobs) - 6} more")
    return send(cfg, f"{len(jobs)} older matching role{'s' if len(jobs) != 1 else ''} found",
                f"Already open when {_app(cfg)} first looked. Scoring them now.\n" + "\n".join(lines),
                priority=2, tags=["card_index_dividers"], click=_dash(cfg, "/pipeline?status=new"),
                kind="digest", key="backlog:" + ",".join(str(j["id"]) for j in sorted(jobs, key=lambda j: j["id"]))[:200])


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
                click=_dash(cfg, "/today"), kind="digest", key=f"digest:{datetime.now().date().isoformat()}")


def system_alert(cfg: Config, message: str, key: str | None = None, cooldown_hours: float = 6) -> bool:
    """A problem that needs the user. `key` rate-limits repeats of the same problem."""
    if key and not db.kv_claim_stamp(f"alert:{key}", cooldown_hours * 60):
        return False
    return send(cfg, f"{_app(cfg)} needs attention", message, priority=4, tags=["warning"],
                click=_dash(cfg, "/sources"), kind="alert",
                key=f"alert:{key}:{now_iso()[:16]}" if key else None)


def notify_test(cfg: Config) -> bool:
    return send(cfg, f"{_app(cfg)} test", "Notifications are working. Tap to open the dashboard.",
                priority=3, tags=["white_check_mark"], click=_dash(cfg, "/"), kind="test", now=True)
