-- headstart/db.py SCHEMA at v0.4.0 (181f048), the published release: an upgrade fixture.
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
