"""Pay: market ranges from posted salaries Headstart has seen, base vs on-target earnings, offers,
and a negotiation brief."""
from __future__ import annotations

import re

from . import db, truth
from .config import Config, load_areas, load_profile
from .util import now_iso

_OTE = re.compile(r"\bOTE\b|on[- ]target earnings|on[- ]target compensation|target total (cash|comp)", re.I)
_VAR = re.compile(r"\b(commission|variable (pay|comp\w*)|incentive (pay|plan|comp\w*)|sales incentive)\b", re.I)
_SPLIT = re.compile(r"\b(\d{2})\s*/\s*(\d{2})\b[^.]{0,40}?\b(split|mix|base|pay mix|variable)\b|"
                    r"\b(split|mix)\b[^.]{0,30}?\b(\d{2})\s*/\s*(\d{2})\b", re.I)
_SENIOR = re.compile(r"\b(senior|sr\.?|lead|principal|staff|iii|iv)\b", re.I)
_ENTRY = re.compile(r"\b(associate|junior|jr\.?|entry|i)\b(?!\w)", re.I)


def pay_kind(job: dict) -> dict:
    """Is the posted range base salary or on-target earnings (base + commission)?"""
    text = " ".join(str(job.get(k) or "") for k in ("comp", "description"))
    out = {"kind": "base", "split": None, "variable": bool(_VAR.search(text))}
    if _OTE.search(text):
        out["kind"] = "ote"
    m = _SPLIT.search(text)
    if m:
        a, b = (m.group(1), m.group(2)) if m.group(1) else (m.group(5), m.group(6))
        if a and b and int(a) + int(b) == 100:
            out["split"] = f"{a}/{b}"
            out["variable"] = True
    if out["kind"] == "base" and not job.get("comp_max"):
        out["kind"] = "unknown"
    return out


def level(title: str) -> str:
    t = re.sub(r"\(.*?\)", "", title or "")
    if _SENIOR.search(t):
        return "senior"
    if _ENTRY.search(t):
        return "entry"
    return "mid"


def where(job: dict) -> str:
    if job.get("area"):
        return job["area"]
    loc = f"{job.get('location') or ''} {job.get('workplace') or ''}".lower()
    if job.get("remote") == 1 or "remote" in loc:
        return "Remote (US)"
    return "Elsewhere in the US"


def _pct(vals: list[int], p: float) -> int | None:
    v = sorted(vals)
    if not v:
        return None
    k = (len(v) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return int(v[lo] + (v[hi] - v[lo]) * (k - lo))


def market(cfg: Config) -> dict:
    rows = db.q("SELECT company, title, location, workplace, remote, area, comp, comp_min, comp_max, description, "
                "country FROM jobs WHERE tier='core' AND comp_max BETWEEN 40000 AND 450000 "
                "AND (country IS NULL OR country IN ('US','USA','United States'))")
    groups: dict[tuple, list] = {}
    ote = 0
    for r in rows:
        mid = ((r["comp_min"] or r["comp_max"]) + r["comp_max"]) // 2
        pk = pay_kind(r)
        ote += pk["kind"] == "ote"
        for g in ((where(r), level(r["title"])), ("All", level(r["title"])), ("All", "all")):
            groups.setdefault(g, []).append({"mid": mid, "min": r["comp_min"] or r["comp_max"], "max": r["comp_max"],
                                              "ote": pk["kind"] == "ote"})
    table = []
    for (w, lv), items in sorted(groups.items(), key=lambda x: (x[0][0] != "All", x[0][0], x[0][1])):
        mids = [i["mid"] for i in items]
        table.append({"where": w, "level": lv, "n": len(items), "p25": _pct(mids, .25), "median": _pct(mids, .5),
                      "p75": _pct(mids, .75), "min_median": _pct([i["min"] for i in items], .5),
                      "max_median": _pct([i["max"] for i in items], .5),
                      "ote_share": round(100 * sum(i["ote"] for i in items) / len(items))})
    return {"rows": table, "n": len(rows), "ote_share": round(100 * ote / len(rows)) if rows else None}


def market_for_prompt(cfg: Config, job: dict | None) -> dict:
    m = market(cfg)
    want = {("All", "all"), ("All", level((job or {}).get("title", "")))}
    if job:
        want.add((where(job), level(job.get("title", ""))))
    return {f"{r['where']}, {r['level']}": {k: r[k] for k in ("n", "p25", "median", "p75", "ote_share")}
            for r in m["rows"] if (r["where"], r["level"]) in want}


# ---- offers -------------------------------------------------------------------------

FIELDS_INT = ("base", "variable", "equity_year", "signing", "benefits_year", "pto_days", "travel_pct", "eq_shares",
              "eq_cliff_months", "eq_refresh_year")
FIELDS_REAL = ("eq_strike", "eq_price", "eq_vest_years")


def _int(v) -> int | None:
    s = re.sub(r"[^\d.]", "", str(v or ""))
    if not s:
        return None
    n = float(s)
    if re.search(r"\d\s*k\b", str(v), re.I):
        n *= 1000
    return int(n)


def save_offer(form: dict, offer_id: int | None = None) -> int:
    fields = {k: _int(form.get(k)) for k in FIELDS_INT}
    for k in FIELDS_REAL:
        v = re.sub(r"[^\d.]", "", str(form.get(k) or ""))
        fields[k] = float(v) if v else None
    fields["eq_type"] = form.get("eq_type") if form.get("eq_type") in ("rsu", "options", "rsu_private") else None
    fields["ticker"] = (str(form.get("ticker") or "").strip().upper() or None)
    fields.update({k: (str(form.get(k) or "").strip() or None)
                   for k in ("company", "title", "variable_kind", "workplace", "area", "deadline", "notes")})
    if form.get("job_id"):
        fields["job_id"] = int(form["job_id"])
        job = db.job(fields["job_id"])
        if job:
            fields["company"] = fields["company"] or job["company"]
            fields["title"] = fields["title"] or job["title"]
    if not fields.get("company"):
        raise ValueError("company is required")
    fields["updated_at"] = now_iso()
    if offer_id:
        db.update("offers", offer_id, fields)
        return offer_id
    fields["created_at"] = now_iso()
    oid = db.insert("offers", fields)
    if fields.get("job_id"):
        db.update("jobs", fields["job_id"], {"outcome": "offer", "outcome_at": now_iso(), "follow_up_at": None})
        db.event(fields["job_id"], "outcome:offer", "offer details entered")
    return oid


def offers() -> list[dict]:
    return db.q("SELECT * FROM offers ORDER BY id DESC")


def delete_offer(oid: int) -> None:
    db.x("DELETE FROM offers WHERE id=?", (oid,))


def compare(cfg: Config) -> list[dict]:
    areas = load_areas(cfg)
    home = areas.get("home") or ""
    idx = {n: (a or {}).get("cost_index") for n, a in (areas.get("areas") or {}).items()}
    out = []
    for o in offers():
        base, var = o.get("base") or 0, o.get("variable") or 0
        ongoing = base + var + (o.get("equity_year") or 0) + (o.get("benefits_year") or 0)
        first = ongoing + (o.get("signing") or 0)
        a = o.get("area") or ""
        adj = None
        if idx.get(a) and idx.get(home) and a not in ("Remote", home):
            adj = int(ongoing * float(idx[home]) / float(idx[a]))
        out.append({**o, "ongoing": ongoing, "first_year": first, "adjusted": adj,
                    "variable_share": round(100 * var / (base + var)) if base + var else None})
    return out


def negotiate(offer_id: int, engine, cfg: Config) -> dict:
    from . import intel
    from .prompts_more import NEGOTIATE_SCHEMA, negotiate_prompt
    o = db.q1("SELECT * FROM offers WHERE id=?", (offer_id,))
    if not o:
        raise KeyError(offer_id)
    job = db.job(o["job_id"]) if o.get("job_id") else None
    profile = load_profile(cfg)
    sal = cfg["search"]["salary"]
    stated = (f"${sal['ask_low']:,}–${sal['ask_high']:,}" if sal.get("ask_low") and sal.get("ask_high")
              else "(no range set)")
    mk = market_for_prompt(cfg, job)
    gd = (intel.card(o["company"], cfg).get("glassdoor") or {}).get("salaries") or []
    out = engine.call("negotiate", negotiate_prompt(o, job, profile, mk, stated, gd, cfg), NEGOTIATE_SCHEMA,
                      model=cfg["ai"]["models"].get("negotiate", "opus"), job_id=o.get("job_id"))
    pool = " ".join(str(v) for v in o.values() if v) + " " + db.dumps(mk) + " " + db.dumps(gd) + " " + stated
    pool += " " + " ".join(f"{int(n):,} {int(n)} {int(n) // 1000}k" for n in re_nums(pool))
    flags = {}
    for i, t in enumerate(out.get("talking_points") or []):
        f = truth.text_flags(t.get("text") or "", t.get("source_ids") or [], profile, extra_pool=pool)
        if f:
            flags[f"t{i}"] = f
    f = truth.text_flags(out.get("script") or "", [], profile, extra_pool=pool + " " + bank_all(profile))
    if f:
        flags["script"] = f
    did = db.insert("drafts", {"job_id": o.get("job_id"), "kind": "negotiate", "payload": {**out, "offer_id": offer_id},
                               "flags": flags, "created_at": now_iso()})
    return db.q1("SELECT * FROM drafts WHERE id=?", (did,))


def re_nums(text: str) -> list[float]:
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", text or "")
            if x.replace(",", "").replace(".", "").isdigit()]


def bank_all(profile: dict) -> str:
    from . import bank
    return bank.all_text(profile)


def latest_brief(offer_id: int) -> dict | None:
    for d in db.q("SELECT * FROM drafts WHERE kind='negotiate' ORDER BY id DESC LIMIT 30"):
        if (d.get("payload") or {}).get("offer_id") == offer_id:
            return d
    return None
