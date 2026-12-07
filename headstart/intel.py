"""Company cards: what a company sells, whether it works with the products the person knows, what its own
staff use (mail, chat, meetings, laptops), recent news, hiring pace, and Glassdoor notes.

Every signal carries its evidence and where it came from, strongest first:
  you       a fact the person entered ("they give staff Macs only")
  dns       the company's public DNS records (mail servers, domain-verification records)
  postings  wording in the company's own job postings, with the sentence quoted
  ai        the model's recall: unverified and possibly out of date, and labelled that way
Glassdoor is never scraped (its terms forbid it and it blocks bots). The person pastes page text in and
it is parsed.
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote

import httpx

from . import db
from .config import Config, load_companies
from .util import age_minutes, clip, median, minutes_between, norm, now_iso, parse_dt

log = logging.getLogger(__name__)

CATEGORIES = ("email", "chat", "meetings", "laptops")
CAT_TEXT = {"email": "Email and docs", "chat": "Chat", "meetings": "Meetings", "laptops": "Laptops"}
SOURCE_TEXT = {"you": "you said", "dns": "DNS records", "postings": "their postings", "ai": "AI recall, unverified"}
SOURCE_RANK = {"you": 0, "dns": 1, "postings": 2, "ai": 3}
STRENGTH_RANK = {"strong": 0, "medium": 1, "weak": 2}



def key(company: str) -> str:
    return norm(re.sub(r"[,.]?\s+(inc|llc|ltd|corp|co)\.?$", "", company or "", flags=re.I))


def domain_for(company: str, cfg: Config) -> str:
    for c in load_companies(cfg):
        if key(c.get("name", "")) == key(company) and c.get("domain"):
            return c["domain"].lower().strip().removeprefix("www.")
    row = db.q1("SELECT domain FROM company_intel WHERE key=?", (key(company),))
    return (row or {}).get("domain") or ""


def sector_for(company: str, cfg: Config) -> str:
    for c in load_companies(cfg):
        if key(c.get("name", "")) == key(company) and c.get("sector"):
            s = c["sector"]
            return "local" if s.startswith("local") else s
    row = db.q1("SELECT recall FROM company_intel WHERE key=?", (key(company),))
    return ((row or {}).get("recall") or {}).get("sector") or "unknown"


def _row(company: str) -> dict:
    k = key(company)
    row = db.q1("SELECT * FROM company_intel WHERE key=?", (k,))
    if not row:
        db.x("INSERT INTO company_intel (key, company, facts, updated_at) VALUES (?,?,?,?)",
             (k, company, None, now_iso()))
        row = db.q1("SELECT * FROM company_intel WHERE key=?", (k,))
    return row


def _save(company: str, **fields) -> None:
    _row(company)
    sets = {k: v for k, v in fields.items()}
    sets["updated_at"] = now_iso()
    enc = db._enc(sets)
    db.x(f"UPDATE company_intel SET {', '.join(f'{k}=?' for k in enc)} WHERE key=?", [*enc.values(), key(company)])


# ---- DNS ------------------------------------------------------------------------

DOH = "https://cloudflare-dns.com/dns-query"


def _doh(client: httpx.Client, name: str, rtype: str) -> list[str]:
    r = client.get(DOH, params={"name": name, "type": rtype}, headers={"accept": "application/dns-json"}, timeout=10)
    r.raise_for_status()
    return [str(a.get("data") or "").strip('"').lower() for a in r.json().get("Answer") or []]


def lookup_dns(domain: str) -> dict:
    out = {"domain": domain, "mx": [], "txt": [], "error": None}
    try:
        with httpx.Client() as c:
            out["mx"] = _doh(c, domain, "MX")
            out["txt"] = [t.replace('" "', "") for t in _doh(c, domain, "TXT")]
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:160]
    return out


def dns_signals(dns: dict) -> list[dict]:
    mx = " ".join(dns.get("mx") or [])
    txt = dns.get("txt") or []
    spf = " ".join(t for t in txt if t.startswith("v=spf1"))
    sig = []

    def add(cat, value, strength, evidence):
        sig.append({"category": cat, "value": value, "strength": strength, "evidence": evidence, "source": "dns"})

    if "google.com" in mx or "googlemail.com" in mx:
        add("email", "Google Workspace", "strong", "their mail servers are Google's")
    elif "mail.protection.outlook.com" in mx:
        add("email", "Microsoft 365", "strong", "their mail servers are Microsoft's")
    else:
        if "_spf.google.com" in spf:
            add("email", "Google Workspace", "medium", "their SPF record lets Google send their mail")
        if "spf.protection.outlook.com" in spf:
            add("email", "Microsoft 365", "medium", "their SPF record lets Microsoft send their mail")
    for t in txt:
        if t.startswith("ms=ms"):
            add("email", "Microsoft 365", "weak", "a Microsoft 365 domain-verification record exists (common even at Google shops)")
        elif t.startswith("slack-domain-verification"):
            add("chat", "Slack", "medium", "a Slack domain-verification record exists")
        elif t.startswith("zoom_verify") or t.startswith("zoom-domain-verification"):
            add("meetings", "Zoom", "medium", "a Zoom domain-verification record exists")
        elif t.startswith("webexdomainverification") or t.startswith("ciscocidomainverification"):
            add("meetings", "Webex", "medium", "a Webex domain-verification record exists")
        elif t.startswith("apple-domain-verification"):
            add("laptops", "Mac", "weak", "an Apple domain-verification record exists: often Apple Business Manager "
                "(managed Macs or iPhones), but other Apple services use it too")
    seen, out = set(), []
    for s in sig:
        k = (s["category"], s["value"], s["strength"])
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


# ---- the company's own postings ------------------------------------------------------

_POSTING_RX = [
    ("chat", "Slack", r"\bslack\b"),
    ("chat", "Google Chat", r"\bgoogle chat\b|\bhangouts chat\b"),
    ("chat", "Microsoft Teams", r"\b(microsoft|ms) teams\b"),
    ("meetings", "Zoom", r"\bzoom\b(?! ?(room|phone|apps?|integration|marketplace))"),
    ("meetings", "Google Meet", r"\bgoogle meet\b"),
    ("meetings", "Webex", r"\bwebex\b"),
    ("email", "Google Workspace", r"\bgoogle workspace\b|\bg ?suite\b|\bgmail\b|\bgoogle (docs|sheets|drive)\b"),
    ("email", "Microsoft 365", r"\b(microsoft|office) 365\b|\bms office\b|\boutlook\b"),
    ("laptops", "Mac", r"\bmac ?books?\b|\bmacs\b|\bapple (laptop|computer|equipment)s?\b|\bmacos\b"),
    ("laptops", "Windows", r"\bwindows (laptop|pc|machine)s?\b"),
    ("laptops", "Choice", r"\b(mac or pc|pc or mac|choice of (laptop|computer|mac))\b"),
]
_INTERNAL = re.compile(r"\b(we use|our team uses|you'?ll (get|receive)|provided|we provide|company[- ]issued|"
                       r"equipment|laptop|perks?|benefits?|tools we use|internal(ly)?|day[- ]to[- ]day|"
                       r"collaborat\w+ (via|on|over|in)|communicat\w+ (via|on|over|in))\b", re.I)


def posting_signals(company: str) -> list[dict]:
    rows = db.q("SELECT description FROM jobs WHERE company=? AND description IS NOT NULL ORDER BY id DESC LIMIT 60",
                (company,))
    found: dict[tuple, dict] = {}
    for r in rows:
        text = re.sub(r"\s+", " ", r["description"] or "")
        for cat, value, rx in _POSTING_RX:
            m = re.search(rx, text, re.I)
            if not m:
                continue
            a, b = max(0, m.start() - 90), min(len(text), m.end() + 90)
            snip = ("…" if a else "") + text[a:b].strip() + ("…" if b < len(text) else "")
            strength = "medium" if _INTERNAL.search(text[a:b]) else "weak"
            k = (cat, value)
            cur = found.get(k)
            if not cur or STRENGTH_RANK[strength] < STRENGTH_RANK[cur["strength"]]:
                found[k] = {"category": cat, "value": value, "strength": strength, "source": "postings",
                            "evidence": snip, "count": (cur or {}).get("count", 0) + 1}
            else:
                cur["count"] += 1
    return list(found.values())


def snippets(company: str, limit: int = 4500) -> str:
    rows = db.q("SELECT title, description FROM jobs WHERE company=? AND description IS NOT NULL "
                "AND status<>'filtered' ORDER BY id DESC LIMIT 3", (company,))
    if not rows:
        rows = db.q("SELECT title, description FROM jobs WHERE company=? AND description IS NOT NULL "
                    "ORDER BY id DESC LIMIT 2", (company,))
    return clip("\n\n".join(f"{r['title']}\n{clip(r['description'], 2000)}" for r in rows), limit)


# ---- AI recall --------------------------------------------------------------------

def recall(company: str, engine, cfg: Config) -> dict:
    from .prompts_more import intel_prompt, intel_schema
    out = engine.call("intel", intel_prompt(company, domain_for(company, cfg), snippets(company), cfg), intel_schema(cfg),
                      model=cfg["ai"]["models"].get("intel", "haiku"))
    out["asked_at"] = now_iso()
    _save(company, recall=out, recall_at=now_iso())
    return out


def recall_signals(rec: dict | None) -> list[dict]:
    out = []
    conf = {"high": "medium", "medium": "weak", "low": "weak"}      # recall never counts as strong
    for t in (rec or {}).get("tools") or []:
        if t.get("category") in CATEGORIES and t.get("value") and t.get("value", "").lower() != "unknown":
            out.append({"category": t["category"], "value": t["value"], "strength": conf.get(t.get("confidence"), "weak"),
                        "source": "ai", "evidence": f"model recall ({t.get('confidence')} confidence)"})
    return out


# ---- news ------------------------------------------------------------------------

_NEWS_FLAGS = [("layoffs", re.compile(r"layoff|lays off|laid off|job cuts|restructur|workforce reduction", re.I)),
               ("acquisition", re.compile(r"acquir|acquisition|merger|merges|to buy|bought by|takes private", re.I)),
               ("funding", re.compile(r"raises|funding|series [a-f]\b|investment led|valuation", re.I)),
               ("leadership", re.compile(r"\b(ceo|cto|cro|president) (steps down|appointed|named|hires)|new ceo", re.I))]


def fetch_news(company: str, days: int = 60) -> list[dict]:
    q = f'"{company}" when:{days}d'
    url = f"https://news.google.com/rss/search?q={quote(q)}&hl=en-US&gl=US&ceid=US:en"
    r = httpx.get(url, timeout=12, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (Headstart)"})
    r.raise_for_status()
    root = ET.fromstring(r.content)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src = (it.findtext("source") or "").strip()
        items.append({"title": title, "link": (it.findtext("link") or "").strip(), "source": src,
                      "published": (it.findtext("pubDate") or "").strip(),
                      "flags": [k for k, rx in _NEWS_FLAGS if rx.search(title)]})
    return items[:12]


# ---- hiring pace, from Headstart's own history --------------------------------------

def velocity(company: str) -> dict:
    rows = db.q("SELECT tier, status, first_seen_at, last_seen_at, repost_of, backlog FROM jobs WHERE company=?",
                (company,))
    se = [r for r in rows if r["tier"] in ("core", "adjacent")]
    since = {}
    for r in se:
        dt = parse_dt(r["first_seen_at"])
        if dt:
            q = f"{dt.year} Q{(dt.month - 1) // 3 + 1}"
            since[q] = since.get(q, 0) + 1
    closed = [minutes_between(r["first_seen_at"], r["last_seen_at"]) for r in se if r["status"] == "closed" and not r["backlog"]]
    return {"postings_seen": len(rows), "se_roles": len(se), "by_quarter": dict(sorted(since.items())),
            "reposts": sum(1 for r in se if r["repost_of"]),
            "median_days_open": round(median([c for c in closed if c]) / 1440, 1) if any(closed) else None,
            "first_seen": min((r["first_seen_at"] for r in rows), default=None)}


# ---- Glassdoor (pasted) ---------------------------------------------------------------

def parse_glassdoor(company: str, text: str, engine, cfg: Config) -> dict:
    from .prompts_more import GLASSDOOR_SCHEMA, glassdoor_prompt
    if len((text or "").strip()) < 80:
        raise ValueError("paste the text of a Glassdoor page first (select all on the page, copy, paste)")
    out = engine.call("glassdoor", glassdoor_prompt(company, text), GLASSDOOR_SCHEMA,
                      model=cfg["ai"]["models"].get("glassdoor", "haiku"))
    prev = (_row(company).get("glassdoor") or {})
    merged = dict(prev)
    for k, v in out.items():
        if isinstance(v, list):
            have = prev.get(k) or []
            seen = {db.dumps(x) for x in have}
            merged[k] = have + [x for x in v if db.dumps(x) not in seen]
        elif v not in (None, ""):
            merged[k] = v
    merged["pasted_at"] = now_iso()
    _save(company, glassdoor=merged, glassdoor_at=now_iso())
    return merged


def clear_glassdoor(company: str) -> None:
    _save(company, glassdoor=None, glassdoor_at=None)


# ---- manual facts --------------------------------------------------------------------

def add_fact(company: str, category: str, value: str, note: str = "") -> None:
    if category not in CATEGORIES:
        raise ValueError("unknown category")
    facts = _row(company).get("facts") or []
    facts = [f for f in facts if f.get("category") != category]
    facts.append({"category": category, "value": value.strip(), "note": note.strip(), "added": now_iso()[:10]})
    _save(company, facts=facts)


def remove_fact(company: str, category: str) -> None:
    facts = [f for f in (_row(company).get("facts") or []) if f.get("category") != category]
    _save(company, facts=facts)


# ---- refresh and the card -------------------------------------------------------------

def refresh(company: str, cfg: Config, engine=None, parts=("dns", "news", "recall"), force: bool = False) -> dict:
    row = _row(company)
    dom = domain_for(company, cfg)
    if dom and dom != row.get("domain"):
        _save(company, domain=dom)
    if "dns" in parts and dom and (force or not row.get("dns_at") or (age_minutes(row["dns_at"]) or 0) > 7 * 1440):
        _save(company, dns=lookup_dns(dom), dns_at=now_iso())
    if "news" in parts and (force or not row.get("news_at") or
                            (age_minutes(row["news_at"]) or 0) > cfg["intel"].get("news_max_age_hours", 24) * 60):
        try:
            _save(company, news=fetch_news(company), news_at=now_iso())
        except Exception as e:
            log.info("news for %s unavailable: %s", company, e)
    if "recall" in parts and engine is not None and (
            force or not row.get("recall_at") or
            (age_minutes(row["recall_at"]) or 0) > cfg["intel"].get("recall_max_age_days", 90) * 1440):
        recall(company, engine, cfg)
    return card(company, cfg)


def set_domain(company: str, domain: str) -> None:
    _save(company, domain=domain.lower().strip().removeprefix("https://").removeprefix("www.").strip("/"),
          dns=None, dns_at=None)


def card(company: str, cfg: Config) -> dict:
    row = _row(company)
    prefer = cfg["intel"].get("prefer") or {}
    sig = [{"category": f["category"], "value": f["value"], "strength": "strong", "source": "you",
            "evidence": f.get("note") or "you entered this"} for f in row.get("facts") or []]
    sig += dns_signals(row.get("dns") or {}) + posting_signals(company) + recall_signals(row.get("recall"))
    tools = {}
    for cat in CATEGORIES:
        items = sorted([s for s in sig if s["category"] == cat],
                       key=lambda s: (SOURCE_RANK[s["source"]], STRENGTH_RANK[s["strength"]]))
        best = items[0] if items else None
        pref = (prefer.get({"chat": "chat", "meetings": "meetings", "laptops": "laptop", "email": "email"}[cat]) or "").lower()
        tools[cat] = {"best": best, "all": items,
                      "matches_pref": bool(best and pref and pref in best["value"].lower()),
                      "pref": prefer.get({"laptops": "laptop"}.get(cat, cat)) or ""}
    rec = row.get("recall") or {}
    return {"company": company, "key": row["key"], "domain": row.get("domain") or domain_for(company, cfg),
            "sector": sector_for(company, cfg), "tools": tools, "recall": rec,
            "integrations": [i for i in rec.get("integrations") or [] if i.get("status") == "yes"],
            "news": row.get("news") or [], "glassdoor": row.get("glassdoor") or {}, "velocity": velocity(company),
            "facts": row.get("facts") or [], "dns_error": (row.get("dns") or {}).get("error"),
            "updated": {"dns": row.get("dns_at"), "news": row.get("news_at"), "recall": row.get("recall_at"),
                        "glassdoor": row.get("glassdoor_at")}}


def summary_text(c: dict | None) -> str:
    """The card as plain text for prompts (prep, negotiation)."""
    if not c:
        return "(no company notes)"
    lines = [f"Company: {c['company']} ({c.get('domain') or 'domain unknown'}), sector: {c.get('sector')}"]
    rec = c.get("recall") or {}
    if rec.get("product") and rec["product"] != "unknown":
        lines.append(f"Product (AI recall, unverified): {rec['product']}")
    if rec.get("customers") and rec["customers"] != "unknown":
        lines.append(f"Customers (AI recall, unverified): {rec['customers']}")
    if c.get("integrations"):
        lines.append("Integrates with (AI recall, unverified): " + ", ".join(i["name"] for i in c["integrations"]))
    for cat, t in (c.get("tools") or {}).items():
        if t.get("best"):
            b = t["best"]
            lines.append(f"{CAT_TEXT[cat]}: {b['value']} ({SOURCE_TEXT[b['source']]}, {b['strength']})")
    for n in (c.get("news") or [])[:5]:
        lines.append(f"News: {n['title']} ({n.get('published', '')[:16]})")
    g = c.get("glassdoor") or {}
    if g.get("overall_rating"):
        lines.append(f"Glassdoor (pasted by the candidate): {g['overall_rating']} overall"
                     + (f", {g['recommend_pct']}% recommend" if g.get("recommend_pct") else ""))
    if g.get("cons"):
        lines.append("Glassdoor cons: " + "; ".join(g["cons"][:5]))
    v = c.get("velocity") or {}
    if v.get("se_roles"):
        lines.append(f"Hiring pace: {v['se_roles']} matching postings seen since {str(v.get('first_seen'))[:10]}")
    return "\n".join(lines)


def companies_in_play() -> list[str]:
    return [r["company"] for r in db.q(
        "SELECT company, MAX(COALESCE(fit_score,0)) s FROM jobs WHERE status NOT IN ('filtered') "
        "AND (fit_score IS NULL OR fit_score>=50 OR status IN ('approved','filled','applied')) "
        "GROUP BY company ORDER BY s DESC")]


def queue_auto(cfg: Config) -> int:
    """Look up companies with roles in play that have no AI recall yet (one low-priority task each)."""
    if not cfg["intel"].get("auto", True):
        return 0
    n = 0
    for company in companies_in_play()[:40]:
        row = db.q1("SELECT recall_at FROM company_intel WHERE key=?", (key(company),))
        if row and row.get("recall_at"):
            continue
        jid = db.scalar("SELECT id FROM jobs WHERE company=? AND status<>'filtered' ORDER BY id DESC LIMIT 1", (company,))
        if jid and db.enqueue("intel", jid, priority=5, payload={"company": company}):
            n += 1
    return n
