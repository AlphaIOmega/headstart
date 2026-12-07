from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path

from .util import dumps, loads, now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT UNIQUE NOT NULL,
  source TEXT NOT NULL, board TEXT, native_id TEXT,
  company TEXT NOT NULL, title TEXT NOT NULL,
  location TEXT, remote INTEGER, workplace TEXT, country TEXT,
  url TEXT, apply_url TEXT,
  description TEXT, department TEXT,
  comp TEXT, comp_min INTEGER, comp_max INTEGER, questions TEXT,
  posted_at TEXT, posted_precise INTEGER DEFAULT 1,
  first_seen_at TEXT NOT NULL, last_seen_at TEXT, miss_count INTEGER DEFAULT 0,
  fresh_at TEXT,
  fingerprint TEXT, repost_of INTEGER,
  status TEXT NOT NULL DEFAULT 'new',
  stage TEXT,
  tier TEXT, loc_verdict TEXT, loc_reason TEXT, area TEXT,
  rule TEXT, priority INTEGER DEFAULT 0,
  fit_score INTEGER, fit TEXT,
  backlog INTEGER DEFAULT 0, manual INTEGER DEFAULT 0,
  notified_at TEXT, scored_at TEXT, ready_at TEXT, approved_at TEXT, filled_at TEXT, applied_at TEXT,
  outcome TEXT, outcome_at TEXT, follow_up_at TEXT, skip_reason TEXT, notes TEXT, error TEXT,
  posting_closed_at TEXT, follow_ups INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS jobs_fp ON jobs(fingerprint);
CREATE INDEX IF NOT EXISTS jobs_board ON jobs(source, board);

CREATE TABLE IF NOT EXISTS packets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL, version INTEGER NOT NULL,
  resume TEXT, letter TEXT, answers TEXT, truth TEXT, keywords TEXT, files TEXT,
  feedback TEXT, stale INTEGER DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT,
  ats TEXT, variant TEXT
);
CREATE INDEX IF NOT EXISTS packets_job ON packets(job_id, version);

CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL, job_id INTEGER, priority INTEGER DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER DEFAULT 0,
  payload TEXT, error TEXT, not_before TEXT,
  created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status, priority);

CREATE TABLE IF NOT EXISTS boards (
  key TEXT PRIMARY KEY, company TEXT, source TEXT, board TEXT, tier TEXT,
  baseline_done INTEGER DEFAULT 0,
  last_ok_at TEXT, last_try_at TEXT, last_error TEXT, last_count INTEGER,
  failures INTEGER DEFAULT 0, next_due_at TEXT, last_ms INTEGER, active INTEGER DEFAULT 1,
  zero_streak INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS career_checks (
  company TEXT PRIMARY KEY, kind TEXT, source TEXT, board TEXT, jobs INTEGER DEFAULT 0, sample TEXT,
  evidence TEXT, detail TEXT, held INTEGER DEFAULT 0, why_held TEXT, covered_by TEXT,
  checked_at TEXT, looked_at TEXT, applied_at TEXT
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, ts TEXT NOT NULL,
  kind TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT, job_id INTEGER,
  title TEXT, message TEXT, priority INTEGER, delivered INTEGER, error TEXT
);

CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, purpose TEXT, model TEXT,
  job_id INTEGER, ok INTEGER, duration_ms INTEGER, cost_usd REAL, error TEXT,
  provider TEXT, tokens_in INTEGER, tokens_out INTEGER
);
CREATE INDEX IF NOT EXISTS llm_ts ON llm_calls(ts);

CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS gap_reviews (
  key TEXT PRIMARY KEY, term TEXT NOT NULL, status TEXT NOT NULL,
  thread TEXT, result TEXT, saved TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS emails (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  msg_id TEXT UNIQUE, received_at TEXT, sender TEXT, sender_domain TEXT, subject TEXT, snippet TEXT,
  job_id INTEGER, kind TEXT, confidence REAL, method TEXT, proposed_outcome TEXT,
  status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS emails_job ON emails(job_id);

CREATE TABLE IF NOT EXISTS interviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL, starts_at TEXT NOT NULL, minutes INTEGER DEFAULT 45, tz TEXT,
  kind TEXT, with_whom TEXT, place TEXT, notes TEXT,
  debrief TEXT, asked TEXT, rating INTEGER, reminded INTEGER DEFAULT 0, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS interviews_job ON interviews(job_id);

CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER, kind TEXT NOT NULL, payload TEXT, flags TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS drafts_job ON drafts(job_id, kind);

CREATE TABLE IF NOT EXISTS stories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL, situation TEXT, task TEXT, action TEXT, result TEXT,
  source_ids TEXT, tags TEXT, flags TEXT, edited INTEGER DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS company_intel (
  key TEXT PRIMARY KEY, company TEXT NOT NULL, domain TEXT, sector TEXT,
  dns TEXT, signals TEXT, recall TEXT, news TEXT, glassdoor TEXT, facts TEXT,
  dns_at TEXT, recall_at TEXT, news_at TEXT, glassdoor_at TEXT, updated_at TEXT,
  sec TEXT, funding TEXT, market TEXT, sec_at TEXT, funding_at TEXT, market_at TEXT
);

CREATE TABLE IF NOT EXISTS answer_library (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  question TEXT NOT NULL, qnorm TEXT, answer TEXT NOT NULL, job_id INTEGER, company TEXT,
  source_ids TEXT, uses INTEGER DEFAULT 0, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suggestions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL, company TEXT, domain TEXT, sector TEXT, reason TEXT, payload TEXT,
  status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS offers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER, company TEXT NOT NULL, title TEXT, base INTEGER, variable INTEGER, variable_kind TEXT,
  equity_year INTEGER, signing INTEGER, benefits_year INTEGER, pto_days INTEGER, travel_pct INTEGER,
  workplace TEXT, area TEXT, deadline TEXT, notes TEXT, created_at TEXT NOT NULL, updated_at TEXT,
  eq_type TEXT, eq_shares INTEGER, eq_strike REAL, eq_price REAL, eq_vest_years REAL, eq_cliff_months INTEGER,
  eq_refresh_year INTEGER, ticker TEXT
);

CREATE TABLE IF NOT EXISTS learning (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  term TEXT NOT NULL, kind TEXT DEFAULT 'skill', plan TEXT, status TEXT NOT NULL DEFAULT 'planned',
  progress INTEGER DEFAULT 0, target_date TEXT, notes TEXT, created_at TEXT NOT NULL, updated_at TEXT, done_at TEXT
);

CREATE TABLE IF NOT EXISTS chats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER, title TEXT, thread TEXT, created_at TEXT NOT NULL, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS chats_job ON chats(job_id);

CREATE TABLE IF NOT EXISTS scan_minutes (
  minute TEXT PRIMARY KEY,
  rounds INTEGER DEFAULT 0, checks INTEGER DEFAULT 0, ok INTEGER DEFAULT 0, failed INTEGER DEFAULT 0,
  found INTEGER DEFAULT 0, matched INTEGER DEFAULT 0, pushed INTEGER DEFAULT 0, ms INTEGER DEFAULT 0,
  extra TEXT
);

CREATE TABLE IF NOT EXISTS cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL, body TEXT, source_ids TEXT, flags TEXT, published INTEGER DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT
);
"""

JSON_COLS = {"rule", "fit", "questions", "resume", "letter", "answers", "truth", "keywords",
             "files", "payload", "thread", "result", "saved", "ats", "flags", "source_ids", "tags",
             "dns", "signals", "recall", "news", "glassdoor", "facts", "plan", "body", "asked", "sec", "funding", "market", "extra"}

# Jobs the user still has something to do with, or that the system is working on.
OPEN_STATUSES = ("new", "low_fit", "ready", "approved", "filled")

_local = threading.local()
_path: Path | None = None
_write_lock = threading.RLock()


def init(path: Path) -> None:
    global _path
    _path = Path(path)
    _path.parent.mkdir(parents=True, exist_ok=True)
    fresh = not _path.exists()
    if getattr(_local, "conn", None) is not None:
        _local.conn.close()
        _local.conn = None
    c = conn()
    with _write_lock:
        c.executescript(SCHEMA)
        _add_missing_columns(c)
        c.commit()
    if fresh:                      # the database holds your applications and sessions: owner-only from the start
        try:
            import os
            os.chmod(_path, 0o600)
        except OSError:
            pass


def _add_missing_columns(c: sqlite3.Connection) -> None:
    """Additive migrations: any column declared in SCHEMA but absent on disk is added."""
    for table, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", SCHEMA, re.S):
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for part in re.split(r",\s*(?![^()]*\))", body):
            part = part.strip()
            m = re.match(r"(\w+)\s+(.*)", part, re.S)
            if not m or m.group(1).upper() in ("PRIMARY", "UNIQUE", "FOREIGN", "CHECK"):
                continue
            col, decl = m.group(1), " ".join(m.group(2).split())
            if col not in have and "PRIMARY KEY" not in decl.upper() and "UNIQUE" not in decl.upper():
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl.replace('NOT NULL', '')}")


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None or getattr(_local, "path", None) != _path:
        if _path is None:
            raise RuntimeError("db.init() has not been called")
        c = sqlite3.connect(str(_path), timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        c.execute("PRAGMA synchronous=NORMAL")
        _local.conn = c
        _local.path = _path
    return c


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in d:
        if k in JSON_COLS and isinstance(d[k], str):
            d[k] = loads(d[k])
    return d


def _enc(fields: dict) -> dict:
    return {k: (dumps(v) if k in JSON_COLS and v is not None and not isinstance(v, str) else v)
            for k, v in fields.items()}


def q(sql: str, args: tuple | list = ()) -> list[dict]:
    return [_row(r) for r in conn().execute(sql, args).fetchall()]


def q1(sql: str, args: tuple | list = ()) -> dict | None:
    return _row(conn().execute(sql, args).fetchone())


def scalar(sql: str, args: tuple | list = ()):
    r = conn().execute(sql, args).fetchone()
    return r[0] if r else None


def x(sql: str, args: tuple | list = ()) -> int:
    with _write_lock:
        cur = conn().execute(sql, args)
        conn().commit()
        return cur.lastrowid or cur.rowcount


def claim_first_push(job_id: int) -> bool:
    """Mark a job as pushed, only if nothing has pushed it yet. True means the caller sends the push.
    Two code paths (or the scanner and the worker) deciding at the same moment can't both win."""
    with _write_lock:
        cur = conn().execute("UPDATE jobs SET notified_at=? WHERE id=? AND notified_at IS NULL",
                             (now_iso(), job_id))
        conn().commit()
        return cur.rowcount == 1


def insert(table: str, fields: dict) -> int:
    f = _enc(fields)
    cols = ", ".join(f)
    marks = ", ".join("?" for _ in f)
    with _write_lock:
        cur = conn().execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(f.values()))
        conn().commit()
        return cur.lastrowid


def update(table: str, row_id: int, fields: dict) -> None:
    if not fields:
        return
    f = _enc(fields)
    sets = ", ".join(f"{k}=?" for k in f)
    x(f"UPDATE {table} SET {sets} WHERE id=?", [*f.values(), row_id])


# ---- jobs ---------------------------------------------------------------

def job(job_id: int) -> dict | None:
    return q1("SELECT * FROM jobs WHERE id=?", (job_id,))


def job_by_uid(uid: str) -> dict | None:
    return q1("SELECT * FROM jobs WHERE uid=?", (uid,))


def known_uids(source: str, board: str) -> dict[str, dict]:
    rows = q("SELECT id, uid, status, miss_count FROM jobs WHERE source=? AND board=?", (source, board))
    return {r["uid"]: r for r in rows}


def set_status(job_id: int, status: str, **fields) -> None:
    update("jobs", job_id, {"status": status, **fields})
    event(job_id, f"status:{status}", fields.get("skip_reason") or fields.get("error"))


def set_stage(job_id: int, stage: str | None) -> None:
    x("UPDATE jobs SET stage=? WHERE id=?", (stage, job_id))


def event(job_id: int | None, kind: str, detail: str | None = None) -> None:
    insert("events", {"job_id": job_id, "ts": now_iso(), "kind": kind, "detail": detail})


def events(job_id: int) -> list[dict]:
    return q("SELECT * FROM events WHERE job_id=? ORDER BY id", (job_id,))


# ---- packets ------------------------------------------------------------

def latest_packet(job_id: int) -> dict | None:
    return q1("SELECT * FROM packets WHERE job_id=? ORDER BY version DESC LIMIT 1", (job_id,))


def packet(packet_id: int) -> dict | None:
    return q1("SELECT * FROM packets WHERE id=?", (packet_id,))


def packets(job_id: int) -> list[dict]:
    return q("SELECT * FROM packets WHERE job_id=? ORDER BY version DESC", (job_id,))


# ---- tasks --------------------------------------------------------------

# Kinds that call the model. Everything else is quick local or network work and runs
# on a separate lane so a five-minute draft never delays a notification.
LLM_KINDS = ("score", "draft", "verify", "answer", "intel", "prep", "followup", "radar", "equity")


def enqueue(kind: str, job_id: int | None, priority: int = 0, payload: dict | None = None,
            dedupe: bool = True, not_before: str | None = None) -> int | None:
    with _write_lock:
        if dedupe and job_id is not None:
            dup = scalar("SELECT id FROM tasks WHERE kind=? AND job_id=? AND status IN ('queued','running')",
                         (kind, job_id))
            if dup:
                return None
        return insert("tasks", {"kind": kind, "job_id": job_id, "priority": priority,
                                "payload": payload, "created_at": now_iso(), "not_before": not_before})


def claim_task(kinds: tuple[str, ...] | None = None, exclude: tuple[str, ...] | None = None) -> dict | None:
    """Atomically take the highest-priority runnable task, optionally limited by kind."""
    where, args = "", []
    if kinds:
        where = f" AND kind IN ({','.join('?' * len(kinds))})"
        args = list(kinds)
    elif exclude:
        where = f" AND kind NOT IN ({','.join('?' * len(exclude))})"
        args = list(exclude)
    with _write_lock:
        t = q1("SELECT * FROM tasks WHERE status='queued' AND (not_before IS NULL OR not_before<=?)"
               + where + " ORDER BY priority DESC, id ASC LIMIT 1", [now_iso(), *args])
        if not t:
            return None
        x("UPDATE tasks SET status='running', started_at=?, attempts=attempts+1 WHERE id=?",
          (now_iso(), t["id"]))
        t["attempts"] += 1
        return t


def finish_task(task_id: int, error: str | None = None, retry_at: str | None = None,
                count_attempt: bool = True) -> None:
    if retry_at:
        # An outage is not the task's fault: it should not use up one of its retries.
        x("UPDATE tasks SET status='queued', error=?, not_before=?, attempts=attempts-? WHERE id=?",
          (error, retry_at, 0 if count_attempt else 1, task_id))
    else:
        x("UPDATE tasks SET status=?, error=?, finished_at=? WHERE id=?",
          ("failed" if error else "done", error, now_iso(), task_id))


def requeue_running() -> None:
    """Tasks left 'running' by a crash or restart go back in the queue."""
    x("UPDATE tasks SET status='queued' WHERE status='running'")


def delay_llm_tasks(until_iso: str) -> None:
    marks = ",".join("?" * len(LLM_KINDS))
    x(f"UPDATE tasks SET not_before=? WHERE status='queued' AND kind IN ({marks}) "
      "AND (not_before IS NULL OR not_before<?)", [until_iso, *LLM_KINDS, until_iso])


def queue_depth() -> dict:
    rows = q("SELECT kind, COUNT(*) n FROM tasks WHERE status IN ('queued','running') GROUP BY kind")
    return {r["kind"]: r["n"] for r in rows}


# ---- kv -----------------------------------------------------------------

def kv_get(k: str, default=None):
    v = scalar("SELECT v FROM kv WHERE k=?", (k,))
    return loads(v, default) if v is not None else default


def kv_set(k: str, v) -> None:
    x("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, dumps(v)))


def kv_del(k: str) -> None:
    x("DELETE FROM kv WHERE k=?", (k,))


def kv_claim_stamp(k: str, cooldown_minutes: float) -> bool:
    """Stamp kv `k` with the time now, unless it already holds a stamp younger than `cooldown_minutes`.
    True means the caller won and should act. Check and stamp happen under the write lock, so threads
    deciding at the same moment (several boards failing in one scan round) cannot both win."""
    from .util import age_minutes
    with _write_lock:
        last = kv_get(k)
        mins = age_minutes(last) if last else None
        if mins is not None and mins < cooldown_minutes:
            return False
        kv_set(k, now_iso())
        return True
