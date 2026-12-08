"""Match explanation (design brief experiment 1): why a role surfaced, in three groups a person can scan.

  met        requirements the posting states that a confirmed career-bank fact supports
  uncertain  requirements only partly supported, a location that needs checking, pay not stated
  against    requirements with nothing behind them, a location that does not work, reasons to hesitate

Each entry carries the posting's own sentence when one can be found ("From the posting") and the confirmed
career-bank fact behind it when the model cited one ("Your career bank"). The score is an estimate, never an
eligibility decision: the page says so next to it.

Skip reasons are separate from changing the search. A reason can propose one exact change to the search
settings; nothing changes until the person approves that change.
"""
from __future__ import annotations

import re

from . import bank

WORD = re.compile(r"[a-z0-9+#]{4,}")
STOP = {"with", "that", "this", "have", "from", "your", "will", "years", "experience", "work", "working", "ability",
        "strong", "skills", "including", "role", "team", "using", "such", "other", "more", "least"}


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+|•", text or "")
    return [p.strip(" -*\t") for p in parts if 20 <= len(p.strip()) <= 400]


def quote_for(item: str, description: str) -> str | None:
    """The posting sentence that shares the most words with a requirement (at least two), clipped."""
    want = {w for w in WORD.findall((item or "").lower()) if w not in STOP}
    if len(want) < 2:
        return None
    best, score = None, 1
    for s in _sentences(description):
        n = len(want & set(WORD.findall(s.lower())))
        if n > score:
            best, score = s, n
    if not best:
        return None
    return best if len(best) <= 180 else best[:177].rsplit(" ", 1)[0] + "…"


def explain(job: dict, profile: dict) -> dict:
    fit = job.get("fit") or {}
    facts = bank.index(profile or {})
    desc = job.get("description") or ""
    out = {"met": [], "uncertain": [], "against": [], "estimate": job.get("fit_score")}
    for mh in fit.get("must_haves") or []:
        fact = next((facts[i] for i in mh.get("evidence_ids") or [] if i in facts), None)
        entry = {"text": mh.get("item", ""), "quote": quote_for(mh.get("item", ""), desc), "fact": fact,
                 "note": mh.get("note") or "", "must": True}
        verdict = mh.get("verdict")
        if verdict == "met" and fact:
            out["met"].append(entry)
        elif verdict == "missing":
            out["against"].append({**entry, "note": entry["note"] or "Nothing in your career bank shows this."})
        else:                      # partial, or "met" without a confirmed fact behind it
            out["uncertain"].append({**entry, "note": entry["note"] or ("Partly supported." if verdict == "partial"
                                                                        else "The model said met, but cited no fact.")})
    loc = fit.get("location") or {}
    if loc.get("verdict") == "maybe":
        out["uncertain"].append({"text": "Location", "quote": job.get("location"), "fact": None,
                                 "note": loc.get("note") or "Needs a check."})
    elif loc.get("verdict") == "no":
        out["against"].append({"text": "Location", "quote": job.get("location"), "fact": None,
                               "note": loc.get("note") or "Outside where you said you would work."})
    if not job.get("comp_max") and not job.get("comp"):
        out["uncertain"].append({"text": "Pay", "quote": None, "fact": None, "note": "The posting does not state pay."})
    for r in fit.get("red_flags") or []:
        out["against"].append({"text": r, "quote": None, "fact": None, "note": ""})
    return out


SKIP_REASONS = {"location": "Location does not work", "pay": "Pay is too low", "role": "Not the kind of role I want",
                "level": "Wrong seniority", "company": "Not this company", "other": "Something else"}


def proposed_change(job: dict, reason: str, cfg) -> dict | None:
    """The one search change a skip reason suggests, shown for approval: {"key", "text", "changes"}."""
    s = cfg["search"]
    if reason == "role" and job.get("title"):
        word = re.escape(job["title"].strip().lower())
        excl = list(s["titles"].get("exclude") or [])
        pattern = rf"^{word}$"
        if pattern in excl:
            return None
        return {"key": "exclude_title", "text": f'Stop showing roles titled exactly "{job["title"]}".',
                "changes": {"search": {"titles": {"exclude": excl + [pattern]}}}}
    if reason == "pay" and job.get("comp_max"):
        floor = (s.get("salary") or {}).get("floor")
        new = int(job["comp_max"]) + 1
        if floor and floor >= new:
            return None
        return {"key": "pay_floor", "text": f"Stop pushing roles whose posted pay tops out below {new:,} "
                                            f"(now: {f'{floor:,}' if floor else 'no floor'}).",
                "changes": {"search": {"salary": {"floor": new}}}}
    return None                  # location, level, company, other: a one-off skip, no search change to suggest
