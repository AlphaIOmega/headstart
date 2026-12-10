"""Board discovery: suggest companies to watch, tune how often each board is polled, and notice
boards that have died or moved. Suggestions wait for the person; tier changes are automatic (they only
change polling frequency) and logged."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import yaml

from . import db
from .config import TIERS, Config, ConfigGuard, load_companies, save_companies
from .util import age_minutes, iso_in, norm, now_iso

log = logging.getLogger(__name__)

PACKS_DIR = Path(__file__).parent / "packs"


def packs() -> list[dict]:
    """Starter packs shipped with Headstart: [{id, name, blurb, companies: [{name, domain, sector, ...}]}]."""
    out = []
    for f in sorted(PACKS_DIR.glob("*.yaml")):
        try:
            doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except Exception:
            log.warning("could not read starter pack %s", f.name)
            continue
        comps = [c for c in doc.get("companies") or [] if isinstance(c, dict) and c.get("name")]
        out.append({"id": f.stem, "name": doc.get("name") or f.stem, "blurb": doc.get("blurb") or "", "companies": comps})
    return out


def _k(s: str) -> str:
    return norm(s).replace(".", "").replace(",", "")


def watched_keys(cfg: Config) -> set[str]:
    keys = set()
    for c in load_companies(cfg):
        keys.add(_k(c.get("name", "")))
        if c.get("domain"):
            keys.add("domain:" + c["domain"].lower())
    return keys


def _suggest(cfg: Config, name: str, domain: str, sector: str, reason: str, kind: str = "company",
             payload: dict | None = None) -> bool:
    w = watched_keys(cfg)
    if kind == "company" and (_k(name) in w or ("domain:" + domain.lower()) in w):
        return False
    if db.scalar("SELECT id FROM suggestions WHERE kind=? AND company=?", (kind, name)):
        return False
    if kind == "job_board" and domain and db.scalar("SELECT id FROM suggestions WHERE kind='job_board' AND domain=?", (domain,)):
        return False
    db.insert("suggestions", {"kind": kind, "company": name, "domain": domain, "sector": sector, "reason": reason,
                              "payload": payload, "created_at": now_iso()})
    return True


def from_pack(cfg: Config, pack_id: str | None = None) -> int:
    """Suggest the companies in one starter pack (or all of them). Nothing is watched without a tap."""
    n = 0
    for pack in packs():
        if pack_id and pack["id"] != pack_id:
            continue
        for c in pack["companies"]:
            n += _suggest(cfg, c["name"], c.get("domain") or "", c.get("sector") or "",
                          f"from the starter pack \"{pack['name']}\"")
    return n


def from_seed(cfg: Config) -> int:
    return from_pack(cfg)


def sector_label(raw: str, cfg: Config) -> str:
    """A suggestion's sector as a short label; held to the person's own sector list when they keep one."""
    label = _k(raw).replace(" ", "-")[:24] or "other"
    own = (cfg.get("intel") or {}).get("sectors") or {}
    own = list(own) if own else []
    if not own:
        return label
    return label if label in own else ("saas" if "saas" in own else "other")


def from_history(cfg: Config) -> int:
    """Companies the person added roles from by hand, but whose board is not watched."""
    n = 0
    for r in db.q("SELECT company, COUNT(*) c FROM jobs WHERE manual=1 GROUP BY company"):
        n += _suggest(cfg, r["company"], "", "", f"you added {r['c']} role(s) from here by hand")
    return n


def industries(cfg: Config, engine) -> list[dict]:
    """Industries that employ people in the person's target roles, their own first-hand ones marked.
    Saved for the companies page. → [{name, why, from_background}]"""
    from . import persona
    from .config import load_profile
    from .prompts_more import INDUSTRY_SCHEMA, industries_prompt
    out = engine.call("discover", industries_prompt(cfg, load_profile(cfg)), INDUSTRY_SCHEMA,
                      model=cfg["ai"]["models"].get("discover", "sonnet"))
    seen, items = set(), []
    for i in out.get("industries") or []:
        name = " ".join(str(i.get("name") or "").split())[:40]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            items.append({"name": name, "why": " ".join(str(i.get("why") or "").split())[:140],
                          "from_background": bool(i.get("from_background"))})
    for s in persona.sectors(cfg):          # what Setup already proposed counts as their background
        if s.lower() not in seen:
            seen.add(s.lower())
            items.insert(0, {"name": s, "why": "", "from_background": True})
    db.kv_set("discover:industries", items[:30])
    return items[:30]


def prefs() -> dict:
    """What the person last asked for on the companies page: {industries, kinds, local}.
    Before 0.5.1 one kind, "public", meant government and universities together; it reads as both."""
    p = dict(db.kv_get("discover:prefs") or {})
    kinds = list(p.get("kinds") or [])
    if "public" in kinds:
        i = kinds.index("public")
        kinds[i:i + 1] = [k for k in ("government", "highered") if k not in kinds]
        p["kinds"] = kinds
    return p


def board_url(raw: str) -> str:
    """A suggested job board's address, or "" when it is not a plain web address worth showing.
    The AI's answer is untrusted: only http(s) links to a real-looking host, and never the general
    job sites (Headstart does not read those, and the person knows them already)."""
    from urllib.parse import urlsplit
    from .prompts_more import GENERAL_BOARDS
    url = " ".join(str(raw or "").split())
    if url and "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or "." not in host or " " in url or len(url) > 300:
        return ""
    if any(host == g.rstrip(".") or host.startswith(g) or ("." + g) in ("." + host) for g in GENERAL_BOARDS):
        return ""
    return url


def board_host(url: str) -> str:
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def job_boards() -> list[dict]:
    """Job boards the person kept: [{id, name, url, focus, why}]. Headstart does not read these; they are
    a list for the person to check, or to set an email alert on."""
    out = []
    for r in db.q("SELECT * FROM suggestions WHERE kind='job_board' AND status='added' ORDER BY company"):
        p = r.get("payload") or {}
        out.append({"id": r["id"], "name": r["company"], "url": p.get("url") or "", "focus": r.get("sector") or "",
                    "why": p.get("why") or ""})
    return out


def drop_board(sid: int) -> None:
    """Take a job board off the kept list (it is not suggested again)."""
    db.x("UPDATE suggestions SET status='dismissed', updated_at=? WHERE id=? AND kind='job_board'", (now_iso(), sid))


def higher_ed() -> dict:
    """The AI's last word on whether colleges and universities hire for the person's roles: {relevant, why}."""
    return db.kv_get("discover:higher_ed") or {}


def from_ai(cfg: Config, engine, choice: dict | None = None, count: int = 15, boards: int = 6) -> int:
    """Ask the AI for employers and job boards. `choice` narrows it: {industries: [...], kinds: [...], local: bool}.
    Colleges and universities are included when the AI judges they hire for the person's roles (or when
    asked for). Employers and boards already watched or suggested before (open, added or dismissed) are not
    asked for again, so asking twice brings new names. Returns the number of new suggestions."""
    from .prompts_more import DISCOVER_SCHEMA, EMPLOYER_TYPES, discover_prompt
    liked = [r["company"] for r in db.q("SELECT company, MAX(fit_score) s FROM jobs WHERE fit_score>=60 "
                                        "GROUP BY company ORDER BY s DESC LIMIT 15")]
    names = [c["name"] for c in load_companies(cfg)]
    before = [r["company"] for r in db.q("SELECT company FROM suggestions WHERE kind='company' ORDER BY id DESC LIMIT 300")]
    before_boards = [r["company"] for r in db.q("SELECT company FROM suggestions WHERE kind='job_board' ORDER BY id DESC LIMIT 80")]
    choice = choice if choice is not None else prefs()
    from . import persona
    from .config import load_profile
    out = engine.call("discover", discover_prompt(liked, names, persona.sectors(cfg), cfg, load_profile(cfg), count=count,
                                                  industries=choice.get("industries") or None, kinds=choice.get("kinds") or None,
                                                  local=bool(choice.get("local")), avoid=before, boards=boards,
                                                  avoid_boards=before_boards),
                      DISCOVER_SCHEMA, model=cfg["ai"]["models"].get("discover", "sonnet"))
    he = out.get("higher_ed")
    if isinstance(he, dict) and "relevant" in he:
        db.kv_set("discover:higher_ed", {"relevant": bool(he.get("relevant")),
                                         "why": " ".join(str(he.get("why") or "").split())[:200], "at": now_iso()})
    n = 0
    for c in out.get("companies") or []:
        if not isinstance(c, dict) or not str(c.get("name") or "").strip():
            continue
        kind = str(c.get("employer_type") or "company").strip().lower()
        kind = kind if kind in EMPLOYER_TYPES else "company"
        n += _suggest(cfg, c["name"].strip(), (c.get("domain") or "").strip().lower(), c.get("sector") or "",
                      "AI suggestion (unverified until its board is found): " + (c.get("why") or ""),
                      payload={"employer_type": kind})
    for b in (out.get("job_boards") or [])[:max(boards, 0) + 4]:
        if not isinstance(b, dict):
            continue
        name = " ".join(str(b.get("name") or "").split())[:60]
        url = board_url(b.get("url") or "")
        if not name or not url:
            continue
        why = " ".join(str(b.get("why") or "").split())[:240]
        n += _suggest(cfg, name, board_host(url), " ".join(str(b.get("focus") or "").split())[:60],
                      "AI suggestion (check it is the board you expect): " + why, kind="job_board",
                      payload={"url": url, "why": why})
    return n


def open_suggestions() -> list[dict]:
    return db.q("SELECT * FROM suggestions WHERE status='open' ORDER BY kind DESC, id")


def dismiss(sid: int) -> None:
    db.x("UPDATE suggestions SET status='dismissed', updated_at=? WHERE id=?", (now_iso(), sid))


def accept(sid: int, cfg: Config, tier: str = "normal", dry_run: bool = False) -> str:
    """Resolve the company's board and add it to config/companies.yaml. Returns a message.
    dry_run reports what would be written and writes nothing. Raises ConfigGuard when the suggestion
    fails a sanity check (unknown board type, no matching company, already watched)."""
    from .sources import SOURCE_NAMES
    from .sources.resolver import resolve
    s = db.q1("SELECT * FROM suggestions WHERE id=?", (sid,))
    if not s:
        raise KeyError(sid)
    if tier not in TIERS:
        raise ConfigGuard(f"unknown tier {tier!r}")
    companies = load_companies(cfg)

    def done(msg: str) -> str:
        if dry_run:
            return "Dry run, nothing written. Would have: " + msg
        save_companies(cfg, companies)
        db.x("UPDATE suggestions SET status='added', updated_at=? WHERE id=?", (now_iso(), sid))
        return msg

    if s["kind"] == "job_board":
        from . import persona
        if dry_run:
            return f"Dry run, nothing written. Would have kept {s['company']} on your job boards list."
        db.x("UPDATE suggestions SET status='added', updated_at=? WHERE id=?", (now_iso(), sid))
        return f"Kept {s['company']} on your job boards list (Sources → Job boards). {persona.app_name(cfg)} does not read it; check it or set an email alert there."
    if s["kind"] == "board_move":
        p = s.get("payload") or {}
        if p.get("source") not in SOURCE_NAMES or not str(p.get("board") or "").strip():
            raise ConfigGuard(f"the suggested board for {s['company']} is not one Headstart can read")
        hits = [c for c in companies if _k(c["name"]) == _k(s["company"])]
        if len(hits) != 1:
            raise ConfigGuard(f"{len(hits)} watched companies are named {s['company']}; expected exactly one")
        was = f"{hits[0].get('source')}:{hits[0].get('board')}"
        hits[0].update(source=p["source"], board=p["board"])
        return done(f"{s['company']} now watched on its {p['source']} board ({p['board']}; was {was}).")
    if _k(s["company"]) in {_k(c.get("name", "")) for c in companies}:
        raise ConfigGuard(f"{s['company']} is already on the watch list")
    entry: dict = {"name": s["company"], "tier": tier}
    if s.get("domain"):
        entry["domain"] = s["domain"]
    if s.get("sector"):
        entry["sector"] = sector_label(s["sector"], cfg)
    etype = (s.get("payload") or {}).get("employer_type") if isinstance(s.get("payload"), dict) else None
    if etype and etype != "company":
        entry["employer_type"] = etype
    try:
        hit = asyncio.run(resolve(entry, cfg))
    except Exception as e:
        hit = {"unresolved": str(e)}
    if hit.get("source"):
        entry.update(source=hit["source"], board=hit["board"])
        msg = f"Added {s['company']}: {hit['source']} board with {hit.get('count', '?')} open jobs."
    else:
        entry["watch_manually"] = True
        msg = f"Added {s['company']}, but no readable job board was found ({hit.get('unresolved')})."
    companies.append(entry)
    return done(msg)


# ---- tier tuning --------------------------------------------------------------------

def plan_tiers(cfg: Config) -> dict:
    """Work out tier changes without writing anything.

    Returns {"changes": [...], "held": reason or "", "hot_before", "hot_after", "boards", "companies"}.
    "held" is set when the plan breaks a sanity bound; a held plan is never applied automatically,
    because a plan that large has so far meant the counting rule was wrong (21 boards on 2026-11-12)."""
    d = cfg["discovery"]
    companies = load_companies(cfg)
    changes = []
    resolved = [c for c in companies if c.get("source") and c.get("board")]
    for c in resolved:
        if c.get("tier_locked"):
            continue
        board = db.q1("SELECT * FROM boards WHERE source=? AND board=?", (c["source"], c["board"]))
        if not board or not board.get("baseline_done"):
            continue
        # Only roles that matched title AND location, and that appeared after the first scan: a board full
        # of solutions-engineer roles in other cities, or a backlog seen on day one, says nothing about speed.
        recent = db.scalar("SELECT COUNT(*) FROM jobs WHERE source=? AND board=? AND tier IN ('core','adjacent') "
                           "AND status<>'filtered' AND backlog=0 AND first_seen_at>=?",
                           (c["source"], c["board"], iso_in(days=-90))) or 0
        ever = db.scalar("SELECT COUNT(*) FROM jobs WHERE source=? AND board=? AND tier IN ('core','adjacent') "
                         "AND status<>'filtered' AND backlog=0", (c["source"], c["board"])) or 0
        first = db.scalar("SELECT MIN(first_seen_at) FROM jobs WHERE source=? AND board=?", (c["source"], c["board"]))
        old = first and (age_minutes(first) or 0) > int(d.get("slow_after_days", 120)) * 1440
        tier = c.get("tier") or "normal"
        new = tier
        if recent >= int(d.get("hot_after_matches", 3)) and tier != "hot":
            new = "hot"
        elif tier == "normal" and old and ever == 0:
            new = "slow"
        if new != tier:
            changes.append({"company": c["name"], "from": tier, "to": new, "at": now_iso(),
                            "why": f"{recent} new roles matching your titles and areas in 90 days" if new == "hot" else
                                   f"no matching roles in {d.get('slow_after_days', 120)}+ days"})
    hot_before = sum(1 for c in resolved if (c.get("tier") or "normal") == "hot")
    hot_after = hot_before + sum(1 for ch in changes if ch["to"] == "hot")
    limit, share = int(d.get("max_tier_changes", 3)), float(d.get("max_hot_share", 0.35))
    held = ""
    if len(changes) > limit:
        held = f"{len(changes)} tier changes planned in one run; the limit is {limit}"
    elif hot_after > hot_before and len(resolved) >= 10 and hot_after > share * len(resolved):   # a share of a tiny list means nothing
        held = (f"{hot_after} of {len(resolved)} boards would be hot; the limit is "
                f"{int(share * len(resolved))} ({share:.0%})")
    return {"changes": changes, "held": held, "hot_before": hot_before, "hot_after": hot_after,
            "boards": len(resolved), "companies": companies}


def tier_plan_text(plan: dict) -> list[str]:
    """The dry-run output: one line per planned change, then the verdict."""
    lines = [f"{ch['company']}: {ch['from']} -> {ch['to']} ({ch['why']})" for ch in plan["changes"]]
    lines.append(f"{len(plan['changes'])} change(s); hot boards {plan['hot_before']} -> {plan['hot_after']} "
                 f"of {plan['boards']}")
    if plan["held"]:
        lines.append("HELD, nothing would be written: " + plan["held"])
    return lines


def tune_tiers(cfg: Config, dry_run: bool = False, force: bool = False) -> list[dict]:
    """Apply the tier plan and return the changes written ([] when nothing was).

    dry_run (or discovery.auto_tier: "dry") logs the plan and writes nothing. A plan that breaks a
    sanity bound is held: nothing is written, the plan is kept in kv "tier_held" and one alert is
    pushed. force applies a held plan (`headstart tiers --apply --force`, after reading it)."""
    mode = cfg["discovery"].get("auto_tier", True)
    if not mode and not (dry_run or force):
        return []
    plan = plan_tiers(cfg)
    changes = plan["changes"]
    dry = dry_run or (str(mode).lower() == "dry" and not force)
    for line in tier_plan_text(plan):
        log.info("tier tuning%s: %s", " (dry run)" if dry else "", line)
    if dry or not changes:
        return []
    if plan["held"] and not force:
        db.kv_set("tier_held", {"at": now_iso(), "why": plan["held"], "changes": changes})
        log.warning("tier tuning held, nothing written: %s", plan["held"])
        from . import notify
        notify.system_alert(cfg, f"Tier tuning was held: {plan['held']}. Nothing changed. "
                                 "Run `headstart tiers` to read the plan.", key="tier_held", cooldown_hours=24)
        return []
    by_name = {ch["company"]: ch["to"] for ch in changes}
    for c in plan["companies"]:
        if c.get("name") in by_name and c.get("source") and c.get("board") and not c.get("tier_locked"):
            c["tier"] = by_name[c["name"]]
    save_companies(cfg, plan["companies"])
    db.kv_set("tier_log", ((db.kv_get("tier_log") or []) + changes)[-60:])
    db.kv_del("tier_held")
    return changes


# ---- dead or moved boards ----------------------------------------------------------------

def check_dead(cfg: Config) -> int:
    from .sources.resolver import resolve
    n = 0
    for b in db.q("SELECT * FROM boards WHERE active=1 AND failures>=8 AND (last_ok_at IS NULL OR last_ok_at<?)",
                  (iso_in(days=-3),)):
        c = next((c for c in load_companies(cfg) if c.get("source") == b["source"] and c.get("board") == b["board"]), None)
        if not c:
            continue
        probe = {k: v for k, v in c.items() if k not in ("source", "board")}
        try:
            hit = asyncio.run(resolve(probe, cfg))
        except Exception as e:
            hit = {"unresolved": str(e)}
        if hit.get("source") and (hit["source"], hit["board"]) != (b["source"], b["board"]):
            n += _suggest(cfg, c["name"], c.get("domain", ""), c.get("sector", ""),
                          f"its {b['source']} board has failed since {str(b.get('last_ok_at') or '')[:10]}; "
                          f"found a {hit['source']} board with {hit.get('count', '?')} jobs",
                          kind="board_move", payload={"source": hit["source"], "board": hit["board"]})
        else:
            n += _suggest(cfg, c["name"], c.get("domain", ""), c.get("sector", ""),
                          f"its {b['source']} board has failed every scan since {str(b.get('last_ok_at') or 'the start')[:10]} "
                          "and no other board was found. Remove it, or add its roles by URL.", kind="board_dead")
    return n


def remove_company(name: str, cfg: Config) -> None:
    companies = [c for c in load_companies(cfg) if _k(c["name"]) != _k(name)]
    save_companies(cfg, companies)
    db.x("UPDATE suggestions SET status='added', updated_at=? WHERE company=? AND kind='board_dead'", (now_iso(), name))
