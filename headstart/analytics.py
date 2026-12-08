"""Outcome analytics: which applications get answers, and does speed matter?

"Response" means a human moved the application forward: responded, screen, interview or offer.
A rejection is an answer but not a response. Suggestions only change settings when the person accepts.
"""
from __future__ import annotations

from datetime import datetime

from . import db, notify
from .config import Config, set_override
from .util import iso_in, minutes_between, now_iso

POSITIVE = ("responded", "screen", "interview", "offer")
SPEED_BUCKETS = [("under 2 hours", 120), ("2 to 24 hours", 1440), ("1 to 3 days", 4320), ("over 3 days", None)]
SCORE_BANDS = [("under 50", 0, 49), ("50–59", 50, 59), ("60–69", 60, 69), ("70+", 70, 100)]


def applied_rows() -> list[dict]:
    rows = db.q("SELECT j.*, (SELECT COUNT(*) FROM packets p WHERE p.job_id=j.id) versions, "
                "(SELECT variant FROM packets p WHERE p.job_id=j.id ORDER BY version DESC LIMIT 1) variant "
                "FROM jobs j WHERE j.applied_at IS NOT NULL")
    return rows


def _speed(r: dict) -> str | None:
    m = minutes_between(r.get("fresh_at") or r.get("first_seen_at"), r.get("applied_at"))
    if m is None:
        return None
    for label, limit in SPEED_BUCKETS:
        if limit is None or m < limit:
            return label
    return None


def _band(r: dict) -> str | None:
    s = r.get("fit_score")
    if s is None:
        return "unscored"
    return next(label for label, lo, hi in SCORE_BANDS if lo <= s <= hi)


def _group(rows: list[dict], keyfn, order: list[str] | None = None) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        k = keyfn(r)
        if k:
            groups.setdefault(k, []).append(r)
    keys = [k for k in (order or []) if k in groups] + sorted(k for k in groups if k not in (order or []))
    out = []
    for k in keys:
        g = groups[k]
        decided = [r for r in g if r.get("outcome")]
        pos = sum(1 for r in g if r.get("outcome") in POSITIVE)
        out.append({"label": k, "n": len(g), "answered": len(decided), "responses": pos,
                    "interviews": sum(1 for r in g if r.get("outcome") in ("interview", "offer")),
                    "rate": round(100 * pos / len(g)) if g else None})
    return out


def report(cfg: Config) -> dict:
    from . import intel
    rows = applied_rows()
    sector_cache: dict[str, str] = {}

    def sector(r):
        if r["company"] not in sector_cache:
            sector_cache[r["company"]] = intel.sector_for(r["company"], cfg)
        return sector_cache[r["company"]]

    total_pos = sum(1 for r in rows if r.get("outcome") in POSITIVE)
    return {
        "n": len(rows), "responses": total_pos,
        "rate": round(100 * total_pos / len(rows)) if rows else None,
        "rejected": sum(1 for r in rows if r.get("outcome") == "rejected"),
        "silent": sum(1 for r in rows if not r.get("outcome") or r.get("outcome") == "no_response"),
        "closed_after_apply": sum(1 for r in rows if r.get("posting_closed_at")),
        "speed": _group(rows, _speed, [b[0] for b in SPEED_BUCKETS]),
        "score": _group(rows, _band, [b[0] for b in SCORE_BANDS]),
        "sector": _group(rows, sector),
        "area": _group(rows, lambda r: r.get("area") or ("remote" if r.get("loc_verdict") == "yes" else "other")),
        "source": _group(rows, lambda r: r.get("source")),
        "versions": _group(rows, lambda r: "first draft" if (r.get("versions") or 0) <= 1 else "redrafted"),
        "variant": _group(rows, lambda r: r.get("variant") or "none"),
        "suggestions": suggestions(rows, cfg),
    }


def suggestions(rows: list[dict], cfg: Config) -> list[dict]:
    """Threshold changes the data supports. Only offered with enough applications behind them."""
    n_min = int(cfg["analytics"].get("min_sample", 8))
    bands = {b["label"]: b for b in _group(rows, _band)}
    out = []
    lo, hi = bands.get("50–59"), [bands[k] for k in ("60–69", "70+") if k in bands]
    hi_n = sum(b["n"] for b in hi)
    hi_rate = round(100 * sum(b["responses"] for b in hi) / hi_n) if hi_n else None
    cur = cfg["ai"].get("auto_draft_min_fit", 60)
    if lo and lo["n"] >= n_min and hi_n >= n_min and hi_rate is not None and lo["rate"] >= hi_rate and cur > 50:
        out.append({"setting": "ai.auto_draft_min_fit", "value": 50, "current": cur,
                    "why": f"roles scored 50–59 got responses {lo['rate']}% of the time ({lo['n']} applications), "
                           f"as often as 60+ ({hi_rate}% of {hi_n}). Drafting them automatically saves you a tap."})
    if hi_n >= n_min and hi_rate is not None and bands.get("60–69") and bands.get("70+"):
        a, b = bands["60–69"], bands["70+"]
        if a["n"] >= n_min and b["n"] >= n_min and a["rate"] + 20 <= b["rate"] and cur < 70:
            out.append({"setting": "ai.auto_draft_min_fit", "value": 65, "current": cur,
                        "why": f"roles scored 60–69 responded {a['rate']}% of the time vs {b['rate']}% for 70+. "
                               "Drafting fewer, stronger roles automatically may be a better use of evenings."})
    return out


def accept(cfg: Config, setting: str, value, dry_run: bool = False) -> dict:
    """Apply a threshold change. Bounds live in config.OVERRIDE_BOUNDS (ConfigGuard if broken);
    dry_run returns {"setting", "from", "to"} and writes nothing."""
    plan = set_override(cfg, setting, value, dry_run=dry_run)
    if not dry_run:
        db.event(None, "setting_changed", f"{setting}: {plan['from']} -> {plan['to']}")
    return plan


def bullet_stats(cfg: Config) -> list[dict]:
    """Which career-bank entries appear in packets that were sent, and how those applications went."""
    from . import bank
    from .config import load_profile
    idx = bank.index(load_profile(cfg))
    stats: dict[str, dict] = {}
    for r in db.q("SELECT j.id, j.outcome, p.resume, p.letter FROM jobs j JOIN packets p ON p.job_id=j.id "
                  "WHERE j.applied_at IS NOT NULL AND p.version=(SELECT MAX(version) FROM packets WHERE job_id=j.id)"):
        p = {"resume": db.loads(r["resume"], {}) if isinstance(r["resume"], str) else r["resume"] or {},
             "letter": db.loads(r["letter"], {}) if isinstance(r["letter"], str) else r["letter"] or {}}
        ids = set()
        for e in p["resume"].get("experiences") or []:
            for b in e.get("bullets") or []:
                ids.update(b.get("source_ids") or [])
        ids.update((p["resume"].get("summary") or {}).get("source_ids") or [])
        for para in p["letter"].get("paragraphs") or []:
            ids.update(para.get("source_ids") or [])
        for i in ids:
            s = stats.setdefault(i, {"id": i, "text": idx.get(i, "(no longer in the bank)"), "used": 0, "responses": 0})
            s["used"] += 1
            s["responses"] += int(r["outcome"] in POSITIVE)
    out = sorted(stats.values(), key=lambda s: (-s["used"], s["id"]))
    for s in out:
        s["rate"] = round(100 * s["responses"] / s["used"]) if s["used"] else None
    return out


def weekly(cfg: Config) -> bool:
    since = iso_in(days=-7)
    found = db.scalar("SELECT COUNT(*) FROM jobs WHERE status<>'filtered' AND first_seen_at>=?", (since,)) or 0
    ready = db.scalar("SELECT COUNT(*) FROM jobs WHERE ready_at>=?", (since,)) or 0
    applied = db.scalar("SELECT COUNT(*) FROM jobs WHERE applied_at>=?", (since,)) or 0
    replies = db.scalar("SELECT COUNT(*) FROM jobs WHERE outcome_at>=? AND outcome IN ('responded','screen','interview','offer')",
                        (since,)) or 0
    ivs = db.scalar("SELECT COUNT(*) FROM interviews WHERE starts_at>=? AND starts_at<?", (since, now_iso())) or 0
    rep = report(cfg)
    lines = [f"{found} matching roles found, {ready} packets ready, {applied} applications sent",
             f"{replies} positive replies, {ivs} interviews"]
    if rep["n"]:
        lines.append(f"All time: {rep['responses']} responses from {rep['n']} applications ({rep['rate']}%)")
    if rep["suggestions"]:
        lines.append("A threshold change is suggested on Insights.")
    from . import persona
    return notify.send(cfg, f"Your week in {persona.app_name(cfg)}", "\n".join(lines), priority=2, tags=["bar_chart"],
                       click=notify._dash(cfg, "/insights"), kind="weekly",
                       key=f"weekly:{datetime.now().strftime('%G-W%V')}")
