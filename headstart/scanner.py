"""Polls every board on its own clock and hands new postings to the pipeline."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime, timedelta

import httpx

from . import db, notify, pipeline, runlog, sources
from .config import Config, load_companies
from .util import age_minutes, humanize_age, now, now_iso

log = logging.getLogger(__name__)


def _interval(tier: str, cfg: Config) -> float:
    iv = cfg["scan"]["intervals_minutes"]
    return float(iv.get(tier or "normal", iv.get("normal", 8)))


def _every(board: dict, cfg: Config) -> float:
    """Minutes between scans of this board. A careers page read as a page (source "page") is a whole
    web page each time, sometimes in a headless browser, so it has a floor an API board does not need."""
    minutes = _interval(board.get("tier") or "normal", cfg)
    if board.get("source") == "page":
        minutes = max(minutes, float(cfg["scan"].get("page_min_minutes", 20)))
    return minutes


def _due_in(minutes: float) -> str:
    return (now() + timedelta(minutes=minutes * random.uniform(0.8, 1.2))).isoformat(timespec="seconds")


OUTAGE_ALERT_HOURS = 24
_SOURCE_NAMES = {"workday": "Workday", "greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby",
                 "smartrecruiters": "SmartRecruiters", "bamboohr": "BambooHR", "rippling": "Rippling",
                 "workable": "Workable", "jibe": "iCIMS", "ukg": "UKG", "page": "careers-page"}


def _server_side(e: Exception) -> bool:
    """The other end is down, overloaded or rate-limiting: a 5xx (Cloudflare's 52x included), a 429,
    a timeout or a refused connection, or a board reader that recognised the platform's maintenance page
    (sources.BoardDown). Not a moved or renamed board (404/403/bad JSON)."""
    if isinstance(e, sources.BoardDown):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        return code >= 500 or code == 429
    return isinstance(e, (httpx.TimeoutException, httpx.NetworkError))


def _outage_alert(board: dict, cfg: Config) -> bool:
    """One alert per platform once its boards have been unreachable for OUTAGE_ALERT_HOURS."""
    mins = age_minutes(board.get("last_ok_at")) if board.get("last_ok_at") else None
    if mins is not None and mins < OUTAGE_ALERT_HOURS * 60:
        return False
    if mins is None and (board.get("failures") or 0) < 8:     # never read yet: fall back to the count
        return False
    src = board["source"]
    down = db.q("SELECT company, last_ok_at FROM boards WHERE active=1 AND source=? AND failures>0 "
                "ORDER BY company", (src,))
    total = db.scalar("SELECT COUNT(*) FROM boards WHERE active=1 AND source=?", (src,)) or len(down)
    names = [d["company"] for d in down] or [board["company"]]
    shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
    since = min((d["last_ok_at"] for d in down if d.get("last_ok_at")), default=board.get("last_ok_at"))
    platform = _SOURCE_NAMES.get(src, src)
    msg = (f"{platform} job boards have been unreachable (server errors) for "
           f"{humanize_age(since) if since else 'a while'}: {shown} ({len(names)} of {total}). "
           "Headstart keeps retrying and catches up when they answer; roles posted there meanwhile "
           "arrive late.")
    return notify.system_alert(cfg, msg, f"outage:{src}", OUTAGE_ALERT_HOURS)


def sync_boards(cfg: Config) -> int:
    """Make the boards table match companies.yaml. Returns the number of active boards."""
    wanted = {}
    for c in load_companies(cfg):
        if c.get("source") and c.get("board") and sources.get(c["source"]):
            wanted[f"{c['source']}:{c['board']}"] = c
    have = {b["key"]: b for b in db.q("SELECT * FROM boards")}
    for key, c in wanted.items():
        tier = c.get("tier") or "normal"
        if key not in have:
            db.insert("boards", {"key": key, "company": c["name"], "source": c["source"], "board": c["board"],
                                 "tier": tier, "next_due_at": now_iso(), "active": 1})
        elif have[key]["tier"] != tier or have[key]["company"] != c["name"] or not have[key]["active"]:
            db.x("UPDATE boards SET tier=?, company=?, active=1 WHERE key=?", (tier, c["name"], key))
    for key in have:
        if key not in wanted and have[key]["active"]:
            db.x("UPDATE boards SET active=0 WHERE key=?", (key,))
    return len(wanted)


class Scanner:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._stop = asyncio.Event()
        self._companies_mtime = 0.0
        self.last_round: dict = {}
        self._failed: dict[str, str] = {}

    def stop(self) -> None:
        self._stop.set()

    def _resync_if_changed(self) -> None:
        p = self.cfg.path("companies")
        mtime = p.stat().st_mtime if p.exists() else 0.0
        if mtime != self._companies_mtime:
            self._companies_mtime = mtime
            n = sync_boards(self.cfg)
            log.info("watching %d boards", n)

    async def run(self) -> None:
        log.info("scanner started")
        async with httpx.AsyncClient(follow_redirects=True,
                                     headers={"User-Agent": self.cfg["scan"]["user_agent"]},
                                     limits=httpx.Limits(max_connections=20)) as client:
            while not self._stop.is_set():
                try:
                    self._resync_if_changed()
                    due = [r["key"] for r in db.q(
                        "SELECT key FROM boards WHERE active=1 AND (next_due_at IS NULL OR next_due_at<=?) "
                        "ORDER BY next_due_at", (now_iso(),))]
                    if due:
                        await self.scan(client, due)
                    await asyncio.to_thread(self._beat)
                except Exception:
                    log.exception("scan round failed")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass

    def _beat(self) -> None:
        """Proof of life for the outside watchdog: written only by a scanner loop that is turning."""
        from . import ops
        last = getattr(self, "_last_beat", 0.0)
        if time.monotonic() - last >= 60:
            self._last_beat = time.monotonic()
            ops.heartbeat(self.cfg, {"last_round": self.last_round})

    async def scan(self, client: httpx.AsyncClient, keys: list[str]) -> dict:
        sem = asyncio.Semaphore(self.cfg["scan"].get("concurrency", 8))
        t0 = time.monotonic()
        self._failed = {}
        results = await asyncio.gather(*(self._scan_board(client, k, sem) for k in keys))
        found = [r for r in results if r]
        backlog_ids = [i for r in found for i in r["backlog"]]
        if backlog_ids:
            marks = ",".join("?" * len(backlog_ids))
            jobs = db.q(f"SELECT * FROM jobs WHERE id IN ({marks}) ORDER BY priority DESC", backlog_ids)
            await asyncio.to_thread(notify.backlog_digest, jobs, self.cfg)
        self.last_round = {"boards": len(keys), "ok": len(found),
                           "new": sum(r["new"] for r in found), "matched": sum(r["matched"] for r in found),
                           "pushed": sum(r["pushed"] for r in found), "backlog": len(backlog_ids),
                           "seconds": round(time.monotonic() - t0, 1)}
        try:                # the Log page's record of when boards were searched; never worth failing a scan for
            runlog.record_scan(self.last_round, failed=self._failed,
                               found={r["key"]: r["new"] for r in found if r["new"]},
                               matched={r["key"]: r["matched"] for r in found if r["matched"]})
        except Exception:
            log.exception("could not record the scan")
        if self.last_round["new"] or len(keys) > 10:
            log.info("scan: %s", self.last_round)
        return self.last_round

    async def _scan_board(self, client: httpx.AsyncClient, key: str, sem: asyncio.Semaphore) -> dict | None:
        async with sem:
            board = db.q1("SELECT * FROM boards WHERE key=?", (key,))
            if not board:
                return None
            tier = board["tier"] or "normal"
            mod = sources.get(board["source"])
            t0 = time.monotonic()
            db.x("UPDATE boards SET last_try_at=? WHERE key=?", (now_iso(), key))
            try:
                postings = await mod.fetch_list(client, board["board"], board["company"], self.cfg)
            except Exception as e:
                failures = (board.get("failures") or 0) + 1
                wait = min(_every(board, self.cfg) * (2 ** min(failures, 5)), 120)
                wait = max(wait, _retry_after_minutes(e))       # the board asked Headstart to slow down
                db.x("UPDATE boards SET failures=?, last_error=?, next_due_at=? WHERE key=?",
                     (failures, f"{type(e).__name__}: {e}"[:200], _due_in(wait), key))
                self._failed[key] = f"{type(e).__name__}: {e}".rstrip(": ")[:160]
                log.warning("%s failed (%d in a row): %s", key, failures, e)
                if _server_side(e):
                    # The board's host is down or overloaded (Workday takes whole data centres down for
                    # maintenance). Nothing for the person to do, and one push per board is noise: one grouped
                    # alert per platform, and only once it has lasted a day.
                    await asyncio.to_thread(_outage_alert, board, self.cfg)
                elif failures == 8:
                    await asyncio.to_thread(
                        notify.system_alert, self.cfg,
                        f"{board['company']}'s job board has failed {failures} scans in a row.",
                        f"board:{key}", 24)
                return None

            baseline = not board.get("baseline_done")
            known = db.known_uids(board["source"], board["board"])
            live = set()
            out = {"key": key, "new": 0, "matched": 0, "pushed": 0, "backlog": []}
            for p in postings:
                if not p.native_id or not p.title:
                    continue
                live.add(p.uid)
                if p.uid in known:
                    continue
                known[p.uid] = {"status": "new"}          # guards against duplicates within one list
                out["new"] += 1
                try:
                    info = pipeline.ingest(p, self.cfg, baseline=baseline, last_ok_at=board.get("last_ok_at"))
                except Exception:
                    log.exception("could not ingest %s", p.uid)
                    continue
                if not info:
                    continue
                out["matched"] += 1
                if info["backlog"]:
                    out["backlog"].append(info["job_id"])
                if info["push"]:
                    out["pushed"] += 1
                    await asyncio.to_thread(notify.job_found, db.job(info["job_id"]), self.cfg)

            self._track_closures(board, live, postings)
            # A board that listed jobs and now lists none, scan after scan, has usually changed shape
            # (new ATS, new API), not emptied overnight.
            zero = (board.get("zero_streak") or 0) + 1 if not postings and (board.get("last_count") or board.get("zero_streak")) else 0
            if zero == 6:
                await asyncio.to_thread(
                    notify.system_alert, self.cfg,
                    f"{board['company']}'s job board has returned no jobs for {zero} scans in a row, after listing some. "
                    "It may have moved to another job board; Sources has a check for that.", f"zero:{key}", 72)
            complete, scope = getattr(postings, "complete", True), getattr(postings, "scope", "all")
            db.x("UPDATE boards SET baseline_done=1, last_ok_at=?, failures=0, last_error=NULL, last_count=?, "
                 "last_ms=?, next_due_at=?, zero_streak=?, coverage=?, scope=?, coverage_note=? WHERE key=?",
                 (now_iso(), len(postings) if postings or not board.get("last_count") else board["last_count"],
                  int((time.monotonic() - t0) * 1000), _due_in(_every(board, self.cfg)), zero,
                  "complete" if complete and scope == "all" else ("search" if complete else "partial"), scope,
                  getattr(postings, "note", "") or None, key))
            return out

    def _track_closures(self, board: dict, live: set[str], postings) -> None:
        track_closures(self.cfg, board, live, postings)


def _retry_after_minutes(e: Exception) -> float:
    """A 429 or 503 with Retry-After: how long the board asked for, in minutes (0 when it did not say)."""
    resp = getattr(e, "response", None)
    try:
        v = (getattr(resp, "headers", None) or {}).get("retry-after")
        return min(float(v) / 60, 24 * 60) if v else 0
    except (TypeError, ValueError):
        return 0


def track_closures(cfg: Config, board: dict, live: set[str], postings) -> str:
    """Count a posting as missing only when this read can vouch for it, and close it only after several such
    reads over real time. Returns why misses were not counted ("" when they were).

    A miss counts when the read was complete (no page cap or total left unread), returned something (an empty
    answer from a board that had jobs is a glitch), did not lose more than half of a sizeable board at once, and
    covered the same scope the posting was last seen in (a search with other terms says nothing about it). A role
    closes after `scan.closed_after_misses` such misses AND `scan.closed_after_hours` since the first, so a burst
    of scans after the computer wakes, or a clock that jumped, cannot close it."""
    complete, scope = getattr(postings, "complete", True), getattr(postings, "scope", "all")
    rows = db.q("SELECT id, uid, status, miss_count, first_missed_at, seen_scope, posting_closed_at FROM jobs "
                "WHERE source=? AND board=? AND (status IN ('new','low_fit','ready','approved','filled') "
                "OR (status='applied' AND posting_closed_at IS NULL))",
                (board["source"], board["board"]))
    limit = cfg["scan"].get("closed_after_misses", 3)
    hours = float(cfg["scan"].get("closed_after_hours", 24))
    now = now_iso()
    seen_ids = [r["id"] for r in rows if r["uid"] in live]
    if seen_ids:
        marks = ",".join("?" * len(seen_ids))
        db.x(f"UPDATE jobs SET miss_count=0, first_missed_at=NULL, last_seen_at=?, seen_scope=? WHERE id IN ({marks})",
             [now, scope, *seen_ids])
    last = board.get("last_count") or 0
    if not postings and last:
        return "empty"
    if not complete:
        return "partial"
    # A board that suddenly lists less than half of its usual size is more likely broken than emptied. Its usual
    # size holds through the drop; after three days at the new size, the new size is believed.
    ref = board.get("ref_count") or last
    if ref >= 10 and len(postings) < ref / 2:
        since = board.get("drop_since") or now
        try:
            lasted = (datetime.fromisoformat(now) - datetime.fromisoformat(since)).total_seconds() / 3600
        except ValueError:
            lasted = 0
        if lasted < 72:
            db.x("UPDATE boards SET ref_count=?, drop_since=? WHERE key=?", (ref, since, board["key"]))
            return "drop"
    db.x("UPDATE boards SET ref_count=?, drop_since=NULL WHERE key=?", (len(postings), board["key"]))
    for r in rows:
        if r["uid"] in live:
            continue
        if scope != "all" and (r["seen_scope"] or "") != scope:
            continue                       # last seen under other search terms: this read cannot say
        misses = (r["miss_count"] or 0) + 1
        first = r["first_missed_at"] or now
        try:
            waited = (datetime.fromisoformat(now) - datetime.fromisoformat(first)).total_seconds() / 3600
        except ValueError:
            waited = 0
        if misses >= limit and waited >= hours and r["status"] == "applied":
            # Keep the application; note that the posting is gone (filled, or no longer taking applicants).
            db.update("jobs", r["id"], {"miss_count": misses, "first_missed_at": first, "posting_closed_at": now})
            db.event(r["id"], "posting_closed", "taken down after you applied")
        elif misses >= limit and waited >= hours:
            db.update("jobs", r["id"], {"miss_count": misses, "first_missed_at": first})
            db.set_status(r["id"], "closed", stage=None, skip_reason="posting was taken down")
            db.event(r["id"], "posting_closed", f"not listed in {misses} complete reads over {int(waited)} hours")
        else:
            db.update("jobs", r["id"], {"miss_count": misses, "first_missed_at": first})
    return ""


async def scan_once(cfg: Config, only: list[str] | None = None) -> dict:
    """One pass over every board (or the given keys). Used by `headstart scan`."""
    sync_boards(cfg)
    keys = only or [r["key"] for r in db.q("SELECT key FROM boards WHERE active=1")]
    scanner = Scanner(cfg)
    async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": cfg["scan"]["user_agent"]},
                                 limits=httpx.Limits(max_connections=20)) as client:
        return await scanner.scan(client, keys)
