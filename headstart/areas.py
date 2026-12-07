"""Area fit: household criteria per area, cost-of-living-adjusted pay, in-office day tolerance."""
from __future__ import annotations

import re

from . import db
from .config import Config, load_areas
from .util import median

_DAYS = re.compile(r"\b(\d|one|two|three|four|five)\s*(?:\+\s*)?(?:days?|x)\s*(?:a|per|/|each)?\s*week\b[^.]{0,40}?"
                   r"\b(in[- ]?(the )?office|on[- ]?site|onsite|in[- ]person|at (our|the) (office|hq))", re.I)
_DAYS2 = re.compile(r"\b(in[- ]?(the )?office|on[- ]?site|in[- ]person)\b[^.]{0,30}?\b(\d|one|two|three|four|five)\s*days?", re.I)
_WORD = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def office_days(job: dict) -> int | None:
    text = " ".join(str(job.get(k) or "") for k in ("workplace", "location", "description"))
    m = _DAYS.search(text)
    if m:
        return _WORD.get(m.group(1).lower()) or int(m.group(1))
    m = _DAYS2.search(text)
    if m:
        g = m.group(3).lower()
        return _WORD.get(g) or int(g)
    wp = (job.get("workplace") or "").lower()
    if job.get("remote") == 1 or "remote" in wp:
        return 0
    if "on-site" in wp or "onsite" in wp or "in office" in wp:
        return 5
    return None


def area_name(job: dict, cfg: Config) -> str:
    if job.get("area"):
        return job["area"]
    if job.get("remote") == 1 or "remote" in (job.get("location") or "").lower() or "remote" in (job.get("workplace") or "").lower():
        return "Remote"
    return ""


def _index(areas: dict, name: str):
    a = (areas.get("areas") or {}).get(name) or {}
    return a.get("cost_index")


def criteria_total(a: dict, criteria: list[dict]) -> tuple[int | None, int, list[str]]:
    scores = a.get("scores") or {}
    total, most, missing = 0, 0, []
    for c in criteria:
        w = int(c.get("weight") or 1)
        most += 5 * w
        v = scores.get(c["id"])
        if v in (None, ""):
            missing.append(c["label"])
        else:
            total += int(v) * w
    return (total if len(missing) < len(criteria) else None), most, missing


def job_fit(job: dict, cfg: Config) -> dict:
    areas = load_areas(cfg)
    name = area_name(job, cfg)
    home = areas.get("home") or ""
    a = (areas.get("areas") or {}).get(name) or {}
    idx = _index(areas, home if name == "Remote" else name)
    home_idx = _index(areas, home)
    days = office_days(job)
    out = {"area": name or "not one of your areas", "cost_index": idx, "office_days": days,
           "office_max": a.get("office_days_max"), "office_ok": None, "adjusted": None, "note": a.get("note")}
    if days is not None and a.get("office_days_max") is not None:
        out["office_ok"] = days <= int(a["office_days_max"])
    if idx and home_idx and job.get("comp_max") and name not in ("Remote", home):
        f = float(home_idx) / float(idx)
        out["adjusted"] = {"min": int((job.get("comp_min") or job["comp_max"]) * f), "max": int(job["comp_max"] * f),
                           "home": home}
    t, most, missing = criteria_total(a, areas.get("criteria") or [])
    out.update(criteria_total=t, criteria_max=most, criteria_missing=missing)
    return out


def comparison(cfg: Config) -> list[dict]:
    from .analytics import POSITIVE
    areas = load_areas(cfg)
    crit = areas.get("criteria") or []
    rows = db.q("SELECT area, remote, location, workplace, comp_max, status, outcome, applied_at FROM jobs "
                "WHERE status NOT IN ('filtered')")
    out = []
    for name, a in (areas.get("areas") or {}).items():
        mine = [r for r in rows if area_name(r, cfg) == name]
        applied = [r for r in mine if r["applied_at"]]
        t, most, missing = criteria_total(a, crit)
        out.append({"name": name, "roles": len(mine), "in_play": sum(1 for r in mine if r["status"] in
                                                                     ("new", "ready", "approved", "filled", "applied")),
                    "median_pay": median([r["comp_max"] for r in mine if r["comp_max"]]),
                    "applied": len(applied),
                    "responses": sum(1 for r in applied if r["outcome"] in POSITIVE),
                    "cost_index": a.get("cost_index"), "office_days_max": a.get("office_days_max"),
                    "criteria_total": t, "criteria_max": most, "criteria_missing": missing,
                    "scores": a.get("scores") or {}, "note": a.get("note")})
    return out
