"""Gap review: the terms postings ask for that the career bank does not show.

The person goes through them one card at a time. For each they say they cannot speak to it, or tell
the story; the model asks follow-ups and drafts bank lines from their words only, and they save
them into config/profile.yaml. Rule checks run on save, as they do on a packet.
"""
from __future__ import annotations

import re

from . import bank, db, scoring, truth
from .config import Config, load_profile, save_profile
from .prompts import GAP_SCHEMA, gap_prompt
from .util import clip, dumps, norm, now_iso, slugify

MAX_ROUNDS = 3          # follow-up rounds before the model must settle on a draft
IN_PLAY = ("new", "ready", "approved", "filled", "applied")   # low-fit and skipped roles add noise

# Job titles and work arrangements are not experience a story can supply; they stay out of the deck.
_TITLE = re.compile(r"\b(engineer|consultant|architect|manager|specialist|representative|executive|director|"
                    r"administrator|rep|ae|se|tam|csm)s?$|^(senior |sr\.? |lead |principal |enterprise )*"
                    r"(solutions?|sales|pre-?sales) (engineering|consulting)$", re.I)
_PLACE = re.compile(r"\b(remote|hybrid|on-?site|in-office|relocat\w*)\b", re.I)


def answerable(term: str) -> bool:
    t = (term or "").strip()
    return bool(t) and not _TITLE.search(t) and not _PLACE.search(t)


def key(term: str) -> str:
    return norm(term)


# ---- collecting gaps -----------------------------------------------------

def _context_lines(fit: dict, k: str) -> list[str]:
    """Sentences from the fit analysis that mention the term: what the posting actually wants."""
    out = []
    words = [w for w in re.split(r"[\s/-]+", k) if len(w) > 2] or [k]
    for g in fit.get("gaps") or []:
        if k in g.lower() or all(w in g.lower() for w in words):
            out.append(g)
    for mh in fit.get("must_haves") or []:
        if mh.get("verdict") == "met":
            continue
        text = f"{mh.get('item', '')}" + (f" ({mh['note']})" if mh.get("note") else "")
        if k in text.lower() or all(w in text.lower() for w in words):
            out.append(text)
    return out


def collect() -> dict[str, dict]:
    """Every gap term across scored roles, keyed by normalised term, with the roles that ask for it."""
    out: dict[str, dict] = {}
    marks = ",".join("?" * len(IN_PLAY))
    rows = db.q("SELECT id, company, title, status, fit_score, fit FROM jobs "
                f"WHERE fit IS NOT NULL AND status IN ({marks}) ORDER BY fit_score DESC", IN_PLAY)
    for r in rows:
        fit = r["fit"] or {}
        terms = list(scoring.gap_keywords(fit))
        p = db.latest_packet(r["id"])
        terms += ((p or {}).get("keywords") or {}).get("gaps") or []
        seen = set()
        for t in terms:
            k = key(t)
            if not k or k in seen or not answerable(t):
                continue
            seen.add(k)
            g = out.setdefault(k, {"key": k, "term": t.strip(), "jobs": [], "context": [], "best": 0})
            g["jobs"].append({"id": r["id"], "company": r["company"], "title": r["title"],
                              "score": r["fit_score"], "status": r["status"]})
            g["best"] = max(g["best"], r["fit_score"] or 0)
            for line in _context_lines(fit, k):
                line = clip(line, 220)
                if line not in g["context"]:
                    g["context"].append(line)
    for g in out.values():
        g["context"] = g["context"][:3]
    return out


def reviews() -> dict[str, dict]:
    return {r["key"]: r for r in db.q("SELECT * FROM gap_reviews")}


def deck(cfg: Config | None = None) -> tuple[list[dict], list[dict]]:
    """(open cards; reviewed ones, newest first).

    Open cards lead with the terms that hold roles just under the auto-draft line (scored from
    ai.low_fit_below up to ai.auto_draft_min_fit): a role there waits for a tap before any packet is
    drafted, so closing one of these gaps is what gets the next such posting drafted with no wait.
    Then most-asked, then best score."""
    gaps, done = collect(), reviews()
    ai = (cfg or {}).get("ai") or {}
    lo, hi = int(ai.get("low_fit_below", 50)), int(ai.get("auto_draft_min_fit", 60))
    open_, closed = [], []
    for k, g in gaps.items():
        r = done.get(k)
        if r and r["status"] in ("answered", "cant"):
            continue
        g["draft"] = r if r and r["status"] == "draft" else None
        g["near"] = sum(1 for j in g["jobs"] if j["score"] is not None and lo <= j["score"] < hi)
        open_.append(g)
    open_.sort(key=lambda g: (-g["near"], -len(g["jobs"]), -g["best"], g["term"].lower()))
    for r in sorted(done.values(), key=lambda r: r.get("updated_at") or "", reverse=True):
        if r["status"] in ("answered", "cant"):
            r["jobs"] = len((gaps.get(r["key"]) or {}).get("jobs") or [])
            closed.append(r)
    return open_, closed


def _put(term: str, status: str, **fields) -> None:
    k = key(term)
    row = db.q1("SELECT * FROM gap_reviews WHERE key=?", (k,)) or {}
    merged = {"thread": row.get("thread"), "result": row.get("result"), "saved": row.get("saved"), **fields}
    db.x("INSERT INTO gap_reviews (key, term, status, thread, result, saved, updated_at) VALUES (?,?,?,?,?,?,?) "
         "ON CONFLICT(key) DO UPDATE SET term=excluded.term, status=excluded.status, thread=excluded.thread, "
         "result=excluded.result, saved=excluded.saved, updated_at=excluded.updated_at",
         (k, term.strip(), status, *(dumps(merged[c]) if merged[c] is not None else None
                                     for c in ("thread", "result", "saved")), now_iso()))


def mark_cant(term: str) -> None:
    _put(term, "cant")


def reopen(term: str) -> None:
    """Back into the deck. Lines already saved to the bank stay there."""
    db.x("DELETE FROM gap_reviews WHERE key=?", (key(term),))


# ---- the interview -------------------------------------------------------

def clean_thread(thread) -> list[dict]:
    out = []
    for t in thread or []:
        if not isinstance(t, dict):
            continue
        a = str(t.get("a") or "").strip()[:4000]
        if a:
            out.append({"q": str(t.get("q") or "").strip()[:400], "a": a})
    return out[:20]


def interview(term: str, thread: list[dict], engine, cfg: Config) -> dict:
    """One round: draft lines from the candidate's answers so far, and ask what is missing."""
    thread = clean_thread(thread)
    if not thread:
        raise ValueError("say something about it first")
    g = collect().get(key(term)) or {"context": []}
    profile = load_profile(cfg)
    row = db.q1("SELECT * FROM gap_reviews WHERE key=?", (key(term),)) or {}
    done = ((row.get("result") or {}).get("round") or 0) if row.get("status") == "draft" else 0
    rounds_left = MAX_ROUNDS - done
    out = engine.call("gap", gap_prompt(term, g["context"], thread, profile, rounds_left), GAP_SCHEMA,
                      model=cfg["ai"]["models"].get("gap", "sonnet"),
                      effort=(cfg["ai"].get("effort") or {}).get("gap"))
    exp_ids = {e["id"] for e in profile.get("experiences") or []}
    draft = []
    for d in out.get("draft") or []:
        text = " ".join(str(d.get("text") or "").split())
        if text:
            eid = d.get("experience_id") or ""
            draft.append({"text": text, "experience_id": eid if eid in exp_ids else ""})
    questions = [q.strip() for q in out.get("questions") or [] if str(q).strip()][:3]
    if rounds_left <= 0:
        questions = []
    result = {"round": done + 1, "draft": draft, "questions": questions, "complete": bool(out.get("complete")) or not questions,
              "coverage": str(out.get("coverage") or "").strip()}
    for d in result["draft"]:
        d["warnings"] = check(d["text"], thread, profile)
    _put(term, "draft", thread=thread, result=result)
    return result


# ---- checks and saving ---------------------------------------------------

def check(text: str, thread: list[dict], profile: dict) -> list[str]:
    """Rule checks on a line before it enters the bank. Empty list = nothing to confirm."""
    said = " ".join(t["a"] for t in clean_thread(thread))
    pool = said + " " + bank.all_text(profile)
    out = []
    for n in sorted(truth.numbers(text) - truth.numbers(pool)):
        out.append(f"The number {truth._fmt(n)} is not in your answers or your career bank.")
    low, pool_low = text.lower(), pool.lower()
    for phrase in profile.get("never_phrases") or []:
        if phrase.lower() in low:
            out.append(f"Uses '{phrase}', which is on your never-claim list.")
    m = truth.title_claim(text, profile)
    if m:
        out.append(f"'{m.group(0)}' reads as a job title you have not held.")
    names = []
    for i, w in enumerate(re.findall(r"[A-Za-z][\w.+#/-]*", text)):
        if i and w[0].isupper() and w not in truth._COMMON_CAPS and w.lower().strip(".") not in pool_low:
            names.append(w.strip("."))
    if names:
        out.append("Names something you did not mention: " + ", ".join(dict.fromkeys(names)) + ".")
    return out


MAX_LINES_PER_SAVE = 6      # one gap interview settles a handful of lines; more means something is wrong


def save(term: str, lines: list[dict], cfg: Config, force: bool = False, dry_run: bool = False) -> dict:
    """Write the lines into the career bank. Returns {"saved": [ids]} or {"warnings": [...]}.
    dry_run returns {"would_save": [entries with their ids and where they go]} and writes nothing."""
    row = db.q1("SELECT * FROM gap_reviews WHERE key=?", (key(term),)) or {}
    thread = row.get("thread") or []
    profile = load_profile(cfg)
    lines = [{"text": " ".join(str(x.get("text") or "").split())[:600],
              "experience_id": str(x.get("experience_id") or "")} for x in lines or []]
    lines = [x for x in lines if x["text"]]
    if not lines:
        raise ValueError("nothing to save")
    if len(lines) > MAX_LINES_PER_SAVE:
        raise ValueError(f"{len(lines)} lines in one save; the limit is {MAX_LINES_PER_SAVE}")
    warnings = [w for x in lines for w in check(x["text"], thread, profile)]
    if warnings and not force:
        return {"warnings": warnings}
    exps = {e["id"]: e for e in profile.get("experiences") or []}
    taken = set(bank.index(profile))
    saved, planned, today = [], [], now_iso()[:10]
    for x in lines:
        exp = exps.get(x["experience_id"])
        base = f"{exp['id'] if exp else 'fact'}-{slugify(term)[:24].strip('-') or 'gap'}"
        lid, n = base, 2
        while lid in taken:
            lid, n = f"{base}-{n}", n + 1
        taken.add(lid)
        entry = {"id": lid, "text": x["text"], "gap": term.strip(), "added": today}
        if exp:
            exp.setdefault("bullets", []).append(entry)
        else:
            profile.setdefault("confirmed_facts", []).append(entry)
        saved.append(lid)
        planned.append({**entry, "under": exp["id"] if exp else "confirmed_facts"})
    if dry_run:
        return {"would_save": planned}
    save_profile(cfg, profile)
    _put(term, "answered", saved=saved)
    return {"saved": saved}
