"""Resume variants by sector: what a draft leads with, always includes, and never uses."""
from __future__ import annotations

import difflib

from . import bank
from .config import Config, load_profile, load_variants


def for_company(company: str, cfg: Config) -> tuple[str | None, dict]:
    from . import intel
    sector = intel.sector_for(company, cfg)
    for name, v in load_variants(cfg).items():
        if sector in (v.get("sectors") or [name]):
            return name, v
    return None, {}


def prompt_block(name: str | None, v: dict, profile: dict) -> str:
    if not name:
        return ""
    idx = bank.index(profile)
    lines = [f"Variant: {name}"]
    if v.get("emphasis"):
        lines.append(f"Emphasis: {' '.join(str(v['emphasis']).split())}")
    lead = [i for i in v.get("lead_with") or [] if i in idx]
    pin = [i for i in v.get("pin") or [] if i in idx]
    ban = [i for i in v.get("ban") or [] if i in idx]
    if lead:
        lines.append("Lead the current role with these entries, in this order, unless the posting clearly calls for "
                     "something else: " + ", ".join(lead))
    if pin:
        lines.append("Always include these entries somewhere: " + ", ".join(pin))
    if ban:
        lines.append("Never use these entries for this kind of role: " + ", ".join(ban))
    return "<variant>\n" + "\n".join(lines) + "\n</variant>\n\n"


def problems(cfg: Config) -> list[str]:
    idx = bank.index(load_profile(cfg))
    out = []
    for name, v in load_variants(cfg).items():
        for k in ("lead_with", "pin", "ban"):
            for i in v.get(k) or []:
                if i not in idx:
                    out.append(f"variant '{name}' {k} lists '{i}', which is not in the career bank")
    return out


def cited_ids(packet: dict) -> set[str]:
    ids = set((packet.get("resume") or {}).get("summary", {}).get("source_ids") or [])
    for e in (packet.get("resume") or {}).get("experiences") or []:
        for b in e.get("bullets") or []:
            ids.update(b.get("source_ids") or [])
    for p in (packet.get("letter") or {}).get("paragraphs") or []:
        ids.update(p.get("source_ids") or [])
    return ids


def flags(packet: dict, v: dict) -> list[dict]:
    """Ban and pin rules as packet flags: a banned entry cited is a warning, a missing pin a note."""
    out = []
    ids = cited_ids(packet)
    for i in v.get("ban") or []:
        if i in ids:
            out.append({"key": "layout", "level": "warn", "kind": "variant", "resolved": None,
                        "message": f"uses '{i}', which your variant says never to use for this kind of role"})
    missing = [i for i in v.get("pin") or [] if i not in ids]
    if missing:
        out.append({"key": "layout", "level": "warn", "kind": "variant", "resolved": None,
                    "message": "leaves out entries your variant pins: " + ", ".join(missing)})
    return out


def diff(a: dict, b: dict, profile: dict) -> list[dict]:
    """Line diff between two packet versions: [{op: same|add|del, text}]."""
    from .tailor import packet_text
    la = packet_text(a.get("resume") or {}, a.get("letter") or {}, profile).splitlines()
    lb = packet_text(b.get("resume") or {}, b.get("letter") or {}, profile).splitlines()
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=la, b=lb, autojunk=False).get_opcodes():
        if op == "equal":
            out += [{"op": "same", "text": t} for t in la[i1:i2]]
        else:
            out += [{"op": "del", "text": t} for t in la[i1:i2]]
            out += [{"op": "add", "text": t} for t in lb[j1:j2]]
    return out
