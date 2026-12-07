"""The career bank: the only source of facts for drafted documents."""
from __future__ import annotations

import re
from datetime import datetime

from .config import Config, load_profile, save_profile
from .util import now_iso, slugify

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def fmt_month(value) -> str:
    """'2023-01' → 'Jan 2023'; None → 'Present'; anything else is passed through."""
    if not value:
        return "Present"
    s = str(value)
    m = re.match(r"^(\d{4})-(\d{1,2})", s)
    if m:
        return f"{MONTHS[int(m.group(2)) - 1]} {m.group(1)}"
    return s


def date_range(exp: dict) -> str:
    return f"{fmt_month(exp.get('start'))} – {fmt_month(exp.get('end'))}"


def experiences(profile: dict) -> list[dict]:
    """Most recent first: current roles, then by end date, then by start date."""
    def key(e):
        end = str(e.get("end") or "9999-12")
        return (end, str(e.get("start") or ""))
    return sorted(profile.get("experiences") or [], key=key, reverse=True)


def index(profile: dict) -> dict[str, str]:
    """Every citable entry: id → the text it stands for."""
    out: dict[str, str] = {}
    for p in profile.get("positioning") or []:
        out[p["id"]] = p.get("text", "")
    for e in profile.get("experiences") or []:
        head = f"{e.get('title', '')}, {e.get('employer', '')}, {date_range(e)}"
        if e.get("note"):
            head += f" ({e['note']})"
        out[e["id"]] = head
        for b in e.get("bullets") or []:
            out[b["id"]] = b.get("text", "")
    for ed in profile.get("education") or []:
        out[ed["id"]] = " ".join(str(x) for x in (ed.get("degree"), ed.get("field"), ed.get("institution"),
                                                  ed.get("date"), ed.get("detail")) if x)
    for s in profile.get("skills") or []:
        out[s["id"]] = s.get("name", "") + (f" — {s['detail']}" if s.get("detail") else "")
    for x in profile.get("extras") or []:
        out[x["id"]] = x.get("text", "")
    for f in profile.get("confirmed_facts") or []:
        out[f["id"]] = f.get("text", "")
    return {k: v for k, v in out.items() if k}


def all_text(profile: dict) -> str:
    ident = profile.get("identity") or {}
    return "\n".join([*index(profile).values(), *(str(v) for v in ident.values() if v)])


def skills_by_id(profile: dict) -> dict[str, dict]:
    return {s["id"]: s for s in profile.get("skills") or [] if s.get("id")}


def as_text(profile: dict) -> str:
    """The bank as the model reads it: every citable line prefixed with its [id]."""
    lines: list[str] = []
    if profile.get("positioning"):
        lines.append("POSITIONING (true statements about the candidate as a whole)")
        lines += [f"[{p['id']}] {p['text']}" for p in profile["positioning"]]
    lines.append("\nEXPERIENCE (most recent first)")
    for e in experiences(profile):
        note = f" — {e['note']}" if e.get("note") else ""
        lines.append(f"[{e['id']}] {e.get('title')}, {e.get('employer')}, {e.get('location', '')}, "
                     f"{date_range(e)}{note}")
        lines += [f"    [{b['id']}] {b['text']}" for b in e.get("bullets") or []]
    if profile.get("education"):
        lines.append("\nEDUCATION")
        lines += [f"[{ed['id']}] {index(profile)[ed['id']]}" for ed in profile["education"]]
    if profile.get("skills"):
        lines.append("\nSKILLS (the only skills that may be listed)")
        by_cat: dict[str, list[str]] = {}
        for s in profile["skills"]:
            by_cat.setdefault(s.get("category") or "other", []).append(
                f"[{s['id']}] {s['name']}" + (f" ({s['detail']})" if s.get("detail") else ""))
        for cat, items in by_cat.items():
            lines.append(f"  {cat}: " + "; ".join(items))
    more = (profile.get("extras") or []) + (profile.get("confirmed_facts") or [])
    if more:
        lines.append("\nOTHER FACTS")
        lines += [f"[{x['id']}] {x['text']}" for x in more]
    if profile.get("never_claim"):
        lines.append("\nNEVER CLAIM OR IMPLY")
        lines += [f"- {n}" for n in profile["never_claim"]]
    return "\n".join(lines)


def problems(profile: dict) -> list[str]:
    """What blocks drafting. Empty list = the bank is usable."""
    out = []
    if not profile:
        return ["config/profile.yaml is missing or empty"]
    ident = profile.get("identity") or {}
    for f in ("name", "email", "phone", "location"):
        if not ident.get(f):
            out.append(f"identity.{f} is blank")
    if not profile.get("experiences"):
        out.append("no experiences listed")
    seen: set[str] = set()
    for e in profile.get("experiences") or []:
        if not e.get("start"):
            out.append(f"experience '{e.get('id')}' has no start date")
        if not e.get("bullets"):
            out.append(f"experience '{e.get('id')}' has no bullets")
    for kind in ("positioning", "experiences", "education", "skills", "extras", "confirmed_facts"):
        for item in profile.get(kind) or []:
            ids = [item.get("id")] + [b.get("id") for b in item.get("bullets") or []]
            for i in ids:
                if not i:
                    out.append(f"an entry under {kind} has no id")
                elif i in seen:
                    out.append(f"id '{i}' is used twice")
                seen.add(i)
    return out


def add_confirmed_fact(cfg: Config, text: str) -> str:
    profile = load_profile(cfg)
    facts = profile.setdefault("confirmed_facts", [])
    base = "fact-" + (slugify(text)[:28].strip("-") or "note")
    fid, n = base, 2
    existing = set(index(profile))
    while fid in existing:
        fid, n = f"{base}-{n}", n + 1
    facts.append({"id": fid, "text": text.strip(), "added": now_iso()[:10]})
    save_profile(cfg, profile)
    return fid


def first_last(name: str) -> tuple[str, str]:
    parts = (name or "").split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])
