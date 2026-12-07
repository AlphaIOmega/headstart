"""Housekeeping on a clock: interview reminders, Reply Radar, follow-ups, company cards, backups,
tier tuning, the weekly report. Each job records when it last ran (in the database), so a restart
neither repeats nor skips one."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from . import db
from .config import Config
from .util import age_minutes, now_iso

log = logging.getLogger(__name__)

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _due(name: str, minutes: float) -> bool:
    last = db.kv_get(f"periodic:{name}")
    return last is None or (age_minutes(last) or 0) >= minutes


def _at_time(name: str, hhmm: str, weekday: str | None = None) -> bool:
    """True once per day (or week) after the given local time."""
    if not hhmm or ":" not in hhmm:
        return False
    h, m = (int(x) for x in hhmm.split(":"))
    now = datetime.now()
    if weekday and DAYS[now.weekday()] != weekday.lower()[:3]:
        return False
    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if now < target:
        return False
    last = db.kv_get(f"periodic:{name}")
    if not last:
        return True
    from .util import parse_dt
    return parse_dt(last).astimezone() < target.astimezone()


def _mark(name: str) -> None:
    db.kv_set(f"periodic:{name}", now_iso())


def tick(cfg: Config, engine=None) -> list[str]:
    """Run whatever is due. Synchronous; the daemon calls it in a thread once a minute."""
    from . import (analytics, discovery, followup, intel, interviews, learning, ops, pipeline, radar)
    ran = []

    def job(name, fn):
        try:
            fn()
            ran.append(name)
        except Exception:
            log.exception("periodic %s failed", name)
        finally:
            _mark(name)

    job("reminders", lambda: interviews.remind(cfg))
    rc = cfg["radar"]
    if rc.get("enabled") and _due("radar", float(rc.get("poll_minutes", 15))):
        job("radar", lambda: radar.poll(cfg, engine if not pipeline.engine_down() else None))
    if _due("followups", 60):
        job("followups", lambda: followup.housekeeping(cfg, engine_available=not pipeline.engine_down()))
    if _due("intel", 120):
        job("intel", lambda: intel.queue_auto(cfg))
    if _due("equity", 180):
        from . import equity
        job("equity", lambda: equity.queue_auto(cfg))
    if _due("ghosts", 24 * 60):
        job("ghosts", lambda: radar.find_ghosts(cfg))
    if _due("tiers", 24 * 60):
        job("tiers", lambda: discovery.tune_tiers(cfg))
    if _due("dead_boards", 24 * 60):
        job("dead_boards", lambda: discovery.check_dead(cfg))
    cc = cfg["careers"]
    if cc.get("auto") and _due("careers", float(cc.get("recheck_days", 7)) * 1440):
        from . import careers
        job("careers", lambda: careers.run(cfg))
        _mark("careers_retry")              # the full check covers the retry list too
    elif cc.get("auto") and _due("careers_retry", 12 * 60):
        from . import careers
        job("careers_retry", lambda: careers.retry_unfinished(cfg))
    if _due("gap_trend", 24 * 60):
        job("gap_trend", learning.snapshot)
    if _due("logs", 60):
        from . import runlog
        job("logs", lambda: (ops.rotate_logs(cfg), runlog.prune(cfg)))
    if _at_time("backup", cfg["ops"].get("backup_time") or ""):
        job("backup", lambda: ops.backup(cfg))
    wr = (cfg["analytics"].get("weekly_report") or "").split()
    if len(wr) == 2 and _at_time("weekly", wr[1], wr[0]):
        job("weekly", lambda: analytics.weekly(cfg))
    return ran


async def run(cfg: Config, stop: asyncio.Event, engine=None) -> None:
    await asyncio.sleep(20)              # let the scanner and workers settle first
    while not stop.is_set():
        try:
            await asyncio.to_thread(tick, cfg, engine)
        except Exception:
            log.exception("periodic tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except asyncio.TimeoutError:
            pass
