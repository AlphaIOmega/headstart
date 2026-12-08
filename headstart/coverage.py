"""Source coverage and read health (F), kept apart from whether a role is open.

Read health says whether Headstart can currently read a board: ok, partial (it stopped before the end, so roles
there are not closed from it), search (it reads only roles matching your titles), stale (not read for a while),
failing (recent reads failed) or not yet read. Every board has an address a person can open to look for
themselves, so an unreadable board is never a dead end.
"""
from __future__ import annotations

from datetime import datetime

from . import db
from .config import Config
from .util import now

STATES = {"ok": "Read in full", "search": "Reads matching titles only", "partial": "Read in part",
          "stale": "Not read lately", "failing": "Cannot read it now", "unread": "Not read yet"}


def public_url(source: str, board: str) -> str:
    """The board as a person would open it in a browser."""
    b = board or ""
    if source == "page":
        return b.removeprefix("js|").replace("{q}", "")
    if source == "workday" and b.count("|") == 2:
        host, _tenant, site = b.split("|")
        return f"https://{host}/{site}"
    if source == "ukg" and b.count("|") == 2:
        host, tenant, bid = b.split("|")
        return f"https://{host}/{tenant}/JobBoard/{bid}"
    if b.startswith("http"):
        return b
    return {"greenhouse": f"https://job-boards.greenhouse.io/{b}", "lever": f"https://jobs.lever.co/{b}",
            "ashby": f"https://jobs.ashbyhq.com/{b}", "smartrecruiters": f"https://jobs.smartrecruiters.com/{b}",
            "workable": f"https://apply.workable.com/{b}/", "bamboohr": f"https://{b}.bamboohr.com/careers",
            "rippling": f"https://ats.rippling.com/{b}/jobs"}.get(source, "")


def _minutes_since(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return (now() - datetime.fromisoformat(ts)).total_seconds() / 60
    except ValueError:
        return None


def health(board: dict, cfg: Config) -> dict:
    from .scanner import _every
    every = _every(board, cfg)
    since = _minutes_since(board.get("last_ok_at"))
    failures = board.get("failures") or 0
    if failures >= 3:
        state = "failing"
        text = f"The last {failures} reads failed" + (f": {board['last_error']}" if board.get("last_error") else "") + \
               ". Roles here are not closed while it cannot be read."
    elif since is None:
        state, text = "unread", "Waiting for its first read."
    elif since > max(4 * every, 90):
        state, text = "stale", "Not read for a while (the computer may have been asleep). It is read again on the next pass."
    elif board.get("coverage") == "partial":
        state = "partial"
        text = (board.get("coverage_note") or "It stopped before the end of the list") + \
               ". Roles here are not closed from a partial read."
    elif board.get("coverage") == "search":
        state = "search"
        text = "Searched for your titles rather than read in full; a role closes only when the same search no longer lists it."
    else:
        state, text = "ok", "Every posting read on the last pass."
    return {"state": state, "label": STATES[state], "text": text, "review_url": public_url(board.get("source"), board.get("board"))}


def summary(cfg: Config) -> dict:
    rows = db.q("SELECT * FROM boards WHERE active=1")
    counts = {k: 0 for k in STATES}
    for b in rows:
        counts[health(b, cfg)["state"]] += 1
    return {"boards": len(rows), "counts": counts,
            "readable": counts["ok"] + counts["search"] + counts["partial"],
            "attention": counts["failing"] + counts["stale"]}
