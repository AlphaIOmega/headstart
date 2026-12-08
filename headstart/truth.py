"""Truthfulness checks on a drafted packet.

Two layers. Deterministic rules catch what can be proven mechanically: an unknown
source id, a number that is in none of the cited entries, a skill outside the bank, a
tool named in the posting but absent from the bank, an implied job title. A second model
pass then grades every sentence against the sources it cites.

A flag is {"key", "level": "block"|"warn", "kind", "message", "resolved"}. Unresolved
block flags prevent approval. The user clears one by editing the text (their own words
are their own statement) or by confirming it is accurate.
"""
from __future__ import annotations

import hashlib
import logging
import re

from . import bank, db
from .config import Config, load_profile
from .prompts import VERIFY_SCHEMA, verify_prompt
from .util import now_iso

log = logging.getLogger(__name__)

_NUM = re.compile(r"(?<![A-Za-z\d])\$?(\d+(?:,\d{3})*(?:\.\d+)?)\s?(k|m|million|thousand|bn|billion)?\b", re.I)
_MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}

_BANNED_STYLE = ["i am writing to", "passionate", "excited to", "thrilled", "proven track record",
                 "results-driven", "synergy", "fast-paced", "team player", "hit the ground running",
                 "unique blend", "perfect fit", "i believe i would"]

# "as a Solutions Engineer", "my years as a sales engineer", "experienced solutions consultant".
# The built-in titles are always watched; a person's own `guard_titles` in the career bank (the roles
# they are aiming for and have not held, filled in by Setup) are added to them. Either way a title the
# bank shows they have held is never flagged.
_TITLE_LEAD = (r"\b(as an?|as a senior|my (time|years|work|role|experience) as an?|experienced|seasoned|veteran|"
               r"career as an?|background as an?|currently an?|i am an?)\s+((senior|lead|principal|pre-?sales|"
               r"enterprise|technical|staff|junior|associate)\s+)*")
_TITLE_BUILTIN = (r"(solutions?|sales|pre-?sales)\s+(engineer|consultant|architect)|"
                  r"account executive|customer success manager|technical account manager")
_TITLE_CLAIM = re.compile(_TITLE_LEAD + "(?P<title>" + _TITLE_BUILTIN + ")", re.I)
_title_cache: dict[tuple, re.Pattern] = {}


def title_claim(text: str, profile: dict) -> re.Match | None:
    """A phrase that reads as holding a job title the career bank does not show, or None."""
    extra = tuple(sorted({" ".join(str(t).lower().split()) for t in (profile or {}).get("guard_titles") or []
                          if str(t).strip()}))
    if extra not in _title_cache:
        own = "|".join(re.escape(t).replace(r"\ ", r"\s+") + "s?" for t in sorted(extra, key=len, reverse=True))
        _title_cache[extra] = re.compile(
            _TITLE_LEAD + "(?P<title>" + (own + "|" if own else "") + _TITLE_BUILTIN + ")", re.I)
    held = " | ".join((e.get("title") or "").lower() for e in (profile or {}).get("experiences") or [])
    m = _title_cache[extra].search(text or "")
    if m and " ".join(m.group("title").lower().split()).rstrip("s") not in held \
            and " ".join(m.group("title").lower().split()) not in held:
        return m
    return None

_COMMON_CAPS = {"I", "The", "A", "An", "And", "Or", "But", "For", "In", "On", "At", "To", "Of", "With",
                "As", "By", "From", "When", "While", "My", "We", "Our", "It", "This", "That", "These",
                "Those", "If", "Is", "Are", "Was", "Were", "Be", "Not", "No", "Yes", "What", "Where",
                "Why", "How", "Who", "Your", "You", "Their", "They", "He", "She", "Its", "Because",
                "Since", "After", "Before", "Both", "Each", "Every", "Most", "Many", "Some", "Any",
                "US", "USA", "CIO", "CISO", "CEO", "CTO", "VP", "IT", "HR", "Q", "AI"}


def numbers(text: str) -> set[float]:
    out = set()
    for m in _NUM.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        out.add(v * _MULT.get((m.group(2) or "").lower(), 1))
    return out


def _fmt(n: float) -> str:
    return f"{n:,.0f}" if n == int(n) else f"{n:g}"


def packet_items(packet: dict) -> list[dict]:
    """Every checkable piece of a packet: [{key, text, source_ids, part}]"""
    resume, letter = packet.get("resume") or {}, packet.get("letter") or {}
    items = []
    if resume.get("headline"):
        items.append({"key": "headline", "text": resume["headline"], "source_ids": [], "part": "resume"})
    s = resume.get("summary") or {}
    if s.get("text"):
        items.append({"key": "summary", "text": s["text"], "source_ids": s.get("source_ids") or [],
                      "part": "resume"})
    for exp in resume.get("experiences") or []:
        for i, b in enumerate(exp.get("bullets") or []):
            items.append({"key": f"exp:{exp.get('id')}:{i}", "text": b.get("text", ""),
                          "source_ids": b.get("source_ids") or [], "part": "resume",
                          "exp_id": exp.get("id")})
    for i, p in enumerate(letter.get("paragraphs") or []):
        items.append({"key": f"letter:{i}", "text": p.get("text", ""),
                      "source_ids": p.get("source_ids") or [], "part": "letter"})
    return items


def item_label(key: str, profile: dict | None = None) -> str:
    if key == "headline":
        return "Headline"
    if key == "summary":
        return "Summary"
    if key == "competencies":
        return "Skills"
    if key.startswith("letter:"):
        return f"Letter paragraph {int(key.split(':')[1]) + 1}"
    if key.startswith("exp:"):
        _, exp_id, i = key.split(":")
        emp = next((e.get("employer") for e in (profile or {}).get("experiences") or []
                    if e.get("id") == exp_id), exp_id)
        return f"{emp}, bullet {int(i) + 1}"
    return key


def _flag(key: str, level: str, kind: str, message: str) -> dict:
    return {"key": key, "level": level, "kind": kind, "message": message, "resolved": None}


def deterministic_flags(packet: dict, profile: dict, job: dict | None = None) -> list[dict]:
    idx = bank.index(profile)
    exp_ids = {e["id"] for e in profile.get("experiences") or []}
    skill_ids = set(bank.skills_by_id(profile))
    bank_text = bank.all_text(profile)
    bank_words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9+#./-]*", bank_text)}
    held_titles = " | ".join((e.get("title") or "").lower() for e in profile.get("experiences") or [])
    posting = " ".join(str((job or {}).get(k) or "") for k in ("description", "title"))
    company_words = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", (job or {}).get("company") or "")}
    flags: list[dict] = []
    resume = packet.get("resume") or {}

    for sid in resume.get("competencies") or []:
        if sid not in skill_ids:
            flags.append(_flag("competencies", "block", "skill",
                               f"'{sid}' is not a skill in your career bank"))
    for exp in resume.get("experiences") or []:
        if exp.get("id") not in exp_ids:
            flags.append(_flag(f"exp:{exp.get('id')}:0", "block", "source",
                               f"'{exp.get('id')}' is not a job in your career bank"))

    for it in packet_items(packet):
        key, text = it["key"], it["text"]
        cited = [s for s in it["source_ids"] if s in idx]
        for sid in it["source_ids"]:
            if sid not in idx:
                flags.append(_flag(key, "block", "source", f"cites '{sid}', which is not in your career bank"))
        if it["part"] == "resume" and key.startswith("exp:") and not cited:
            flags.append(_flag(key, "block", "source", "cites nothing from your career bank"))

        # Numbers must come from the cited entries (plus the job this bullet sits under).
        pool = " ".join(idx[s] for s in cited)
        if it.get("exp_id") in idx:
            pool += " " + idx[it["exp_id"]]
        allowed = numbers(pool)
        for n in sorted(numbers(text) - allowed):
            where = "anywhere in your career bank" if n not in numbers(bank_text) else "in the entries this line cites"
            flags.append(_flag(key, "block", "number", f"the number {_fmt(n)} does not appear {where}"))

        low = text.lower()
        for phrase in profile.get("never_phrases") or []:
            if phrase.lower() in low:
                flags.append(_flag(key, "block", "never_claim", f"uses '{phrase}', which is on your never-claim list"))
        m = title_claim(text, profile)
        if m:
            flags.append(_flag(key, "block", "title", f"'{m.group(0)}' reads as a job title you have not held"))

        # A capitalised term that the posting uses and the bank never mentions is most
        # likely a tool or method borrowed from the posting.
        for term in _borrowed_terms(text, posting, bank_words, company_words):
            level = "block" if it["part"] == "resume" else "warn"
            flags.append(_flag(key, level, "borrowed",
                               f"mentions '{term}', which is in the posting but not in your career bank"))

        for phrase in _BANNED_STYLE:
            if phrase in low:
                flags.append(_flag(key, "warn", "style", f"uses the stock phrase '{phrase}'"))

    words = lambda t: len((t or "").split())
    if words((resume.get("summary") or {}).get("text")) > 85:
        flags.append(_flag("summary", "warn", "length", "summary runs past 85 words"))
    total = sum(words(p.get("text")) for p in (packet.get("letter") or {}).get("paragraphs") or [])
    if total > 360:
        flags.append(_flag("letter:0", "warn", "length", f"letter is {total} words; aim for under 320"))
    return _dedupe(flags)


def _borrowed_terms(text: str, posting: str, bank_words: set[str], company_words: set[str]) -> list[str]:
    if not posting:
        return []
    out = []
    posting_low = posting.lower()
    for sentence in re.split(r"(?<=[.!?:;])\s+", text):
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9+#./-]*", sentence)
        # An acronym joined to a word ("PMP-certified", "AWS-based") is checked on its own as well.
        tokens += [part for tok in tokens if "-" in tok
                   for part in tok.strip("./-").split("-")[:1] if len(part) >= 2 and part.isupper()]
        for i, tok in enumerate(tokens):
            t = tok.strip("./-")
            is_cap = t[:1].isupper() and (i > 0 or t.isupper() or any(c.isupper() for c in t[1:]))
            if not is_cap or len(t) < 2 or t in _COMMON_CAPS:
                continue
            low = t.lower()
            if low in bank_words or low in company_words or low.rstrip("s") in bank_words:
                continue
            if re.search(r"(?<![a-z0-9])" + re.escape(low) + r"(?![a-z0-9])", posting_low) and t not in out:
                out.append(t)
    return out


def _dedupe(flags: list[dict]) -> list[dict]:
    seen, out = set(), []
    for f in flags:
        k = (f["key"], f["kind"], f["message"])
        if k not in seen:
            seen.add(k)
            out.append(f)
    return out


def llm_flags(packet: dict, profile: dict, job: dict, engine, cfg: Config) -> tuple[list[dict], dict]:
    idx = bank.index(profile)
    items = []
    for it in packet_items(packet):
        if it["key"] == "headline":
            continue
        sources = [{"id": s, "text": idx[s]} for s in it["source_ids"] if s in idx]
        if it.get("exp_id") in idx:
            sources.insert(0, {"id": it["exp_id"], "text": idx[it["exp_id"]]})
        items.append({"key": it["key"], "text": it["text"], "sources": sources})
    if not items:
        return [], {}
    out = engine.call("verify", verify_prompt(items, profile, job), VERIFY_SCHEMA,
                      model=cfg["ai"]["models"].get("verify", "sonnet"), job_id=job.get("id"))
    known = {it["key"] for it in items}
    flags, verdicts = [], {}
    for v in out.get("items") or []:
        if v.get("key") not in known:
            continue
        verdicts[v["key"]] = {"verdict": v.get("verdict"), "note": v.get("note") or ""}
        if v.get("verdict") == "supported":
            continue
        if v.get("verdict") == "stretch":
            flags.append(_flag(v["key"], "warn", "stretch", v.get("note") or "goes a little further than the sources"))
        else:                                   # "unsupported", or anything the schema does not allow
            flags.append(_flag(v["key"], "block", "unsupported", v.get("note") or "not backed by the cited entries"))
    for key in sorted(known - set(verdicts)):   # a line the model skipped has not passed anything
        flags.append(_flag(key, "block", "unchecked", "the AI fact-check returned no verdict for this line"))
    return flags, verdicts


def check_packet(packet_id: int, engine, cfg: Config) -> dict:
    """Run both layers and store the result on the packet. Engine errors propagate."""
    packet = db.packet(packet_id)
    job = db.job(packet["job_id"])
    profile = load_profile(cfg)
    flags = deterministic_flags(packet, profile, job)
    if packet.get("variant"):
        from .config import load_variants
        from .variants import flags as variant_flags
        flags += variant_flags(packet, load_variants(cfg).get(packet["variant"]) or {})
    verdicts: dict = {}
    wanted = bool(cfg["ai"].get("verify_with_llm", True))
    if wanted and engine is not None:
        more, verdicts = llm_flags(packet, profile, job, engine, cfg)
        flags = _dedupe(flags + more)
    elif wanted:
        # The model layer was meant to run and could not. That is not a pass: it blocks until you say
        # you have read the packet yourself (one tap), or the check is run again.
        flags.append(_flag(FACTCHECK_KEY, "block", "unchecked",
                           "the AI fact-check could not run; only the rule checks were applied. "
                           "Read every line yourself before vouching for this packet"))
    else:
        flags.append(_flag(FACTCHECK_KEY, "warn", "unchecked",
                           "the AI fact-check is turned off (ai.verify_with_llm); only the rule checks were applied"))
    seen = item_hashes(packet)
    evidence = evidence_hashes(packet, profile)
    # Lines you edited or confirmed earlier are your statement; they stay settled while their text, and the
    # career-bank entries they cite, are unchanged. (Records from before 0.5 carry no evidence fingerprint.)
    mine = {k: v for k, v in ((packet.get("truth") or {}).get("user") or {}).items()
            if seen.get(k) == v.get("h") and (v.get("e") is None or v.get("e") == evidence.get(k))}
    for f in flags:
        if f["key"] in mine and f["key"] != FACTCHECK_KEY:
            f["resolved"] = mine[f["key"]].get("how") or "confirmed"
    truth = {"flags": flags, "verdicts": verdicts, "checked_at": now_iso(), "seen": seen, "user": mine,
             "model_checked": bool(wanted and engine is not None)}
    db.update("packets", packet_id, {"truth": truth})
    db.event(job["id"], "verified",
             f"version {packet['version']}: {len(blocking(truth))} blocking, "
             f"{sum(1 for f in flags if f['level'] == 'warn')} to glance at")
    return truth


def blocking(truth: dict | None) -> list[dict]:
    return [f for f in (truth or {}).get("flags") or [] if f["level"] == "block" and not f.get("resolved")]


FACTCHECK_KEY = "factcheck"      # the flag that stands for "the model layer did not run"


def _h(text) -> str:
    return hashlib.sha1(" ".join(str(text or "").split()).encode("utf-8")).hexdigest()[:16]


def item_hashes(packet: dict) -> dict[str, str]:
    """A fingerprint of every line a form or file can carry, so a later change cannot go unnoticed."""
    out = {i["key"]: _h(i["text"]) for i in packet_items(packet)}
    out["competencies"] = _h("|".join((packet.get("resume") or {}).get("competencies") or []))
    return out


def evidence_hashes(packet: dict, profile: dict) -> dict[str, str]:
    """For every line, a fingerprint of the career-bank entries it cites, as they read now."""
    idx = bank.index(profile)
    return {i["key"]: _h("|".join(f"{s}={idx.get(s, '')}" for s in i.get("source_ids") or []))
            for i in packet_items(packet)}


def line_hash_of(text) -> str:
    """The fingerprint a line with this text has (what item_hashes stores for it)."""
    return _h(text)


def line_hash(packet: dict, key: str) -> str | None:
    """The fingerprint of one line as it reads now (None for a key that is not a line)."""
    return item_hashes(packet).get(key)


def gate(packet: dict | None) -> list[str]:
    """THE verify gate: why this packet may not be approved or prefilled. Empty list = it passed.

    A packet passes only when (1) check_packet ran on this version, (2) every line is byte-for-byte what
    was checked or what you typed or confirmed yourself, and (3) no blocking flag is open. Approve,
    prefill and the filler itself all ask this one function; nothing else decides."""
    if not packet:
        return ["there is no packet yet"]
    t = packet.get("truth") or {}
    if not t.get("checked_at") or not isinstance(t.get("seen"), dict):
        return ["the fact check has not run on this version"]
    out = []
    changed = [k for k, h in item_hashes(packet).items() if t["seen"].get(k) != h]
    if changed:
        out.append(f"{len(changed)} line{'s' if len(changed) != 1 else ''} changed after the fact check ("
                   + ", ".join(item_label(k) for k in changed[:3]) + ")")
    n = len(blocking(t))
    if n:
        out.append(f"{n} flagged line{'s' if n != 1 else ''} to settle")
    return out


def open_flags(truth: dict | None, key: str | None = None) -> list[dict]:
    return [f for f in (truth or {}).get("flags") or []
            if not f.get("resolved") and (key is None or f["key"] == key)]


def resolve(packet_id: int, key: str, how: str, profile: dict | None = None) -> int:
    """Mark every open flag on one item resolved ('edited' or 'confirmed').

    The decision is recorded for this exact line of this exact version: the line's fingerprint, the
    fingerprint of the career-bank entries it cites (when the profile is given), the flags it settled and
    when. A later change to the line or to its evidence makes the record stop applying."""
    packet = db.packet(packet_id)
    truth = packet.get("truth") or {"flags": []}
    n, settled = 0, []
    for f in truth.get("flags") or []:
        if f["key"] == key and not f.get("resolved"):
            f["resolved"] = how
            settled.append(f.get("kind"))
            n += 1
    # Record the line as yours, as it reads now. An edit is your own words even when nothing was flagged.
    h = item_hashes(packet).get(key)
    if h is not None:
        rec = {"h": h, "how": how, "at": now_iso(), "version": packet.get("version"), "settled": settled}
        if profile is not None:
            rec["e"] = evidence_hashes(packet, profile).get(key)
        truth.setdefault("user", {})[key] = rec
        if isinstance(truth.get("seen"), dict):
            truth["seen"][key] = h
    if n or h is not None:
        db.update("packets", packet_id, {"truth": truth})
    return n


# ---- free text outside a packet ----------------------------------------------
# Follow-up emails, thank-you notes, STAR stories, case studies, negotiation briefs: the
# same rules, applied to one piece of text and the entries it cites.

def text_flags(text: str, source_ids, profile: dict, extra_pool: str = "", ban_ids=()) -> list[str]:
    """Rule checks on one piece of generated text. Returns plain-language problems (empty = clean).

    extra_pool: words the candidate wrote themselves (interview notes, offer details) whose
    numbers and names may be repeated."""
    idx = bank.index(profile)
    ids = [s for s in (source_ids or []) if s]
    out = [f"cites '{s}', which is not in your career bank" for s in ids if s not in idx]
    pool = " ".join(idx[s] for s in ids if s in idx) + " " + (extra_pool or "")
    for s in ids:            # a bullet's job line carries its dates and scale
        for e in profile.get("experiences") or []:
            if any(b.get("id") == s for b in e.get("bullets") or []):
                pool += " " + idx.get(e["id"], "")
    for n in sorted(numbers(text) - numbers(pool)):
        out.append(f"the number {_fmt(n)} is not in the entries it cites")
    low = (text or "").lower()
    for phrase in profile.get("never_phrases") or []:
        if phrase.lower() in low:
            out.append(f"uses '{phrase}', which is on your never-claim list")
    m = title_claim(text, profile)
    if m:
        out.append(f"'{m.group(0)}' reads as a job title you have not held")
    for s in ids:
        if s in set(ban_ids or ()):
            out.append(f"uses '{s}', which you banned for this kind of role")
    return out
