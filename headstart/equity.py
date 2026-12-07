"""Equity: where a company is on the road to an IPO or sale, and what a grant might be worth.

Evidence, strongest first:
  sec       SEC filings (no key): a public ticker, IPO paperwork (S-1/F-1/DRS), private-raise
            notices (Form D), delisting or merger filings; for public companies, revenue, stock-based
            pay and share-count growth from their 10-K facts.
  market    weekly prices from Alpha Vantage, if a free key is set; else a price the person types in.
  pasted    funding details the person pastes from Crunchbase, PitchBook or a news story.
  ai        the model's recall of funding rounds: unverified, possibly out of date, labelled that way.

The calculators show ranges built from config/equity.yaml (rough assumptions the person can edit) and,
for public stocks, from the stock's own history. Nothing here predicts a price, and nothing feeds
the fit score.

Wording rules for everything this module (and its templates) shows:
  - a range, never one number: low to high scenarios, and exit shares as a low-high pair;
  - no odds for this company, no "likely", "plausible", "good" or "great", no "join now";
  - facts with their source and date; what an assumption is and where to change it.
tests/test_equity_wording.py holds these.
"""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta, timezone

import httpx

from . import db
from .config import Config, load_yaml
from .util import age_minutes, now_iso

log = logging.getLogger(__name__)

STAGES = ("early", "growth", "late", "ipo_filed", "public", "recent_ipo", "acquired", "unknown")
STAGE_TEXT = {"early": "Early stage", "growth": "Growth stage", "late": "Late stage",
              "ipo_filed": "IPO paperwork filed", "recent_ipo": "Public, recent IPO", "public": "Public",
              "acquired": "Acquired or taken private", "unknown": "Stage unknown"}
SOURCE_TEXT = {"sec": "SEC filings", "pasted": "you pasted", "ai": "AI recall, unverified", "news": "news headline",
               "history": "Headstart's own history", "market": "price history"}

IPO_FORMS = ("S-1", "S-1/A", "F-1", "F-1/A", "DRS", "DRS/A", "DRSLTR")
PROSPECTUS = ("424B4", "424B1")
PERIODIC = ("10-K", "10-Q", "20-F", "40-F", "10-K/A")
DELIST = ("25", "25-NSE", "15-12B", "15-12G", "15-15D")
MERGER = ("DEFM14A", "SC TO-T", "SC 14D9", "PREM14A", "SC 13E3")


# Sentences that forecast an exit or judge the bet. AI recall is asked not to write them (funding_prompt)
# and any that slip through are dropped before they are shown as "evidence".
PREDICTIVE = re.compile(
    r"\b(likely|unlikely|expected to|expects? to|poised|on track|set to|imminent|soon|should|"
    r"will (ipo|go public|be acquired|exit|list)|good bet|safe bet|strong upside|promising|"
    r"recommend\w*|worth joining|undervalued|overvalued)\b", re.I)


def liquidity_range(value) -> list[float] | None:
    """The assumed share of companies at a stage that reach an IPO or sale within five years, as
    [low, high]. A single number in config/equity.yaml is not shown: one figure reads as a forecast."""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            lo, hi = sorted(float(v) for v in value)
        except (TypeError, ValueError):
            return None
        return [lo, hi] if 0 <= lo <= hi <= 1 else None
    return None


def _pct_range(r: list[float] | None) -> str:
    return f"{r[0] * 100:.0f}–{r[1] * 100:.0f}%" if r else ""


# Planning assumptions used when config/equity.yaml does not give its own. Rough guesses, NOT data: no
# one knows whether or when a private company will exit. They only shape the ranges that are shown.
DEFAULT_STAGES = {
    "early": {"label": "Early stage (seed to Series B)", "liquidity_5y": [0.05, 0.15], "exit_multiples": [0.0, 1.0, 5.0]},
    "growth": {"label": "Growth stage (Series C to D)", "liquidity_5y": [0.15, 0.35], "exit_multiples": [0.3, 1.0, 3.0]},
    "late": {"label": "Late stage (Series E or later)", "liquidity_5y": [0.30, 0.50], "exit_multiples": [0.5, 1.0, 2.0]},
    "ipo_filed": {"label": "IPO paperwork filed", "liquidity_5y": [0.70, 0.90], "exit_multiples": [0.7, 1.1, 1.8]},
}


def assumptions(cfg: Config) -> dict:
    a = load_yaml(cfg.path("equity"), {}) or {}
    a["stages"] = {**{k: dict(v) for k, v in DEFAULT_STAGES.items()}, **(a.get("stages") or {})}
    a.setdefault("dilution_per_year", 0.05)
    a.setdefault("public", {})
    a["public"].setdefault("default_volatility", 0.45)
    a["public"].setdefault("long_run_return", 0.07)
    a["public"].setdefault("shrink", 0.5)
    a.setdefault("target_payout", 1_000_000)
    return a


# ---- SEC -----------------------------------------------------------------------------

def _ua(cfg: Config) -> dict:
    contact = (cfg.get("equity") or {}).get("sec_contact") or ""
    return {"User-Agent": f"Headstart personal job-search tool {contact}".strip()}


def _clean(name: str) -> str:
    n = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    n = re.sub(r"\b(inc|incorporated|corp|corporation|co|company|llc|ltd|plc|holdings?|group|technologies|technology|"
               r"labs|software|the|sa|ag|nv)\b", " ", n)
    return " ".join(n.split())


def find_entity(company: str, cfg: Config) -> dict | None:
    """The company's own SEC filer (CIK, ticker), found through EDGAR full-text search."""
    r = httpx.get("https://efts.sec.gov/LATEST/search-index", params={"q": f'"{company}"'}, headers=_ua(cfg), timeout=20)
    r.raise_for_status()
    want = _clean(company)
    best = None
    for h in r.json().get("hits", {}).get("hits", [])[:100]:
        for dn in h.get("_source", {}).get("display_names", []):
            m = re.match(r"^(.*?)\s+(?:\(([^)]*)\)\s+)?\(CIK (\d+)\)$", dn.strip())
            if not m:
                continue
            name, tick, cik = m.group(1), m.group(2) or "", m.group(3)
            cn = _clean(name)
            if not cn or not (cn == want or cn.startswith(want + " ") or want.startswith(cn + " ")):
                continue
            cand = {"cik": cik.zfill(10), "name": name, "ticker": (tick.split(",")[0].strip() if tick else "")}
            if not best or (cand["ticker"] and not best["ticker"]):
                best = cand
    return best


def sec_profile(cik: str, cfg: Config) -> dict:
    r = httpx.get(f"https://data.sec.gov/submissions/CIK{cik}.json", headers=_ua(cfg), timeout=20)
    r.raise_for_status()
    j = r.json()
    f = j.get("filings", {}).get("recent", {})
    forms = [{"form": f["form"][i], "date": f["filingDate"][i], "acc": f["accessionNumber"][i]}
             for i in range(len(f.get("form", [])))]
    return {"cik": cik, "name": j.get("name"), "tickers": j.get("tickers") or [], "exchanges": j.get("exchanges") or [],
            "sic": j.get("sicDescription"), "former": [x.get("name") for x in j.get("formerNames") or []],
            "forms": [x for x in forms if x["form"] in IPO_FORMS + PROSPECTUS + PERIODIC + DELIST + MERGER + ("D", "D/A", "8-K")][:120]}


def fundamentals(cik: str, cfg: Config) -> dict:
    """Annual revenue, stock-based pay and diluted share count from the company's 10-K facts."""
    r = httpx.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json", headers=_ua(cfg), timeout=40)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    us = r.json().get("facts", {}).get("us-gaap", {})

    def annual(*keys, unit="USD"):
        for k in keys:
            pts = [x for x in us.get(k, {}).get("units", {}).get(unit, []) if x.get("fp") == "FY" and x.get("form", "").startswith(("10-K", "20-F"))
                   and x.get("start") and x.get("end")]
            by_end = {}
            for x in pts:
                days = (datetime.fromisoformat(x["end"]) - datetime.fromisoformat(x["start"])).days
                if 330 <= days <= 400:
                    by_end[x["end"]] = x["val"]
            if by_end:
                return sorted(by_end.items())[-4:]
        return []

    rev = annual("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet")
    sbc = annual("ShareBasedCompensation", "AllocatedShareBasedCompensationExpense")
    shares = annual("WeightedAverageNumberOfDilutedSharesOutstanding", unit="shares")
    out = {"revenue": rev, "sbc": sbc, "shares": shares}
    if len(rev) >= 2 and rev[-2][1]:
        out["revenue_growth"] = round(rev[-1][1] / rev[-2][1] - 1, 3)
    if rev and sbc and rev[-1][1]:
        out["sbc_pct"] = round(sbc[-1][1] / rev[-1][1], 3)
    if len(shares) >= 2 and shares[0][1]:
        yrs = max(1, len(shares) - 1)
        out["dilution_per_year"] = round((shares[-1][1] / shares[0][1]) ** (1 / yrs) - 1, 3)
    return out


def sec_signals(p: dict) -> dict:
    """Read a filing history into stage hints."""
    if not p:
        return {}
    forms = p.get("forms") or []
    now = datetime.now(timezone.utc).date()

    def latest(kinds):
        ds = [x["date"] for x in forms if x["form"] in kinds]
        return max(ds) if ds else None

    def within(d, days):
        return d and (now - datetime.fromisoformat(d).date()).days <= days

    last_periodic, last_ipo, last_prospectus = latest(PERIODIC), latest(IPO_FORMS), latest(PROSPECTUS)
    last_delist, last_merger = latest(DELIST), latest(MERGER)
    form_d = sorted({x["date"] for x in forms if x["form"] in ("D", "D/A")}, reverse=True)
    out = {"ticker": (p.get("tickers") or [""])[0], "last_periodic": last_periodic, "last_ipo_filing": last_ipo,
           "last_prospectus": last_prospectus, "last_delist": last_delist, "last_merger": last_merger,
           "form_d": form_d[:8], "stage": None, "why": ""}
    if last_delist and (not last_periodic or last_delist >= last_periodic):
        out.update(stage="acquired", why=f"filed to deregister its stock on {last_delist}")
    elif out["ticker"] and within(last_periodic, 460):
        if within(last_prospectus, 730):
            out.update(stage="recent_ipo", why=f"IPO prospectus filed {last_prospectus}; trades as {out['ticker']}")
        else:
            out.update(stage="public", why=f"files 10-K/10-Q reports (latest {last_periodic}); trades as {out['ticker']}")
    elif within(last_ipo, 540) and not last_prospectus:
        out.update(stage="ipo_filed", why=f"IPO registration paperwork filed {last_ipo}")
    elif last_merger and within(last_merger, 730) and not within(last_periodic, 200):
        out.update(stage="acquired", why=f"merger filing {last_merger}, no recent quarterly reports")
    elif form_d:
        out["why"] = f"private; {len(form_d)} private-fundraising notice(s) (Form D), latest {form_d[0]}"
    return out


# ---- prices --------------------------------------------------------------------------

def prices(ticker: str, cfg: Config) -> list[tuple[str, float]]:
    """Weekly adjusted closes, oldest first. Needs equity.alphavantage_key."""
    key = (cfg.get("equity") or {}).get("alphavantage_key")
    if not key or not ticker:
        return []
    r = httpx.get("https://www.alphavantage.co/query", params={"function": "TIME_SERIES_WEEKLY_ADJUSTED",
                                                               "symbol": ticker, "apikey": key}, timeout=25)
    r.raise_for_status()
    series = r.json().get("Weekly Adjusted Time Series") or {}
    if not series:
        raise RuntimeError(str(r.json())[:160])
    pts = sorted((d, float(v.get("5. adjusted close") or v.get("4. close"))) for d, v in series.items())
    return pts[-6 * 52:]


def price_stats(pts: list[tuple[str, float]]) -> dict:
    if len(pts) < 30:
        return {}
    closes = [c for _, c in pts]
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0 and closes[i] > 0]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(52)

    def cagr(weeks):
        if len(closes) <= weeks:
            return None
        return round((closes[-1] / closes[-1 - weeks]) ** (52 / weeks) - 1, 3)
    peak, dd = closes[0], 0.0
    for c in closes:
        peak = max(peak, c)
        dd = min(dd, c / peak - 1)
    return {"last": round(closes[-1], 2), "last_date": pts[-1][0], "volatility": round(vol, 3),
            "cagr_3y": cagr(156), "cagr_5y": cagr(260), "max_drawdown": round(dd, 3),
            "high_52w": round(max(closes[-52:]), 2), "low_52w": round(min(closes[-52:]), 2),
            "spark": [round(c, 2) for c in closes[-156::2]]}


# ---- funding recall and pasted funding -------------------------------------------------

def recall_funding(company: str, engine, cfg: Config, pasted: str = "") -> dict:
    from .prompts_more import FUNDING_SCHEMA, funding_prompt
    out = engine.call("funding" if pasted else "equity", funding_prompt(company, pasted), FUNDING_SCHEMA,
                      model=cfg["ai"]["models"].get("funding" if pasted else "equity", "haiku"))
    out["source"] = "pasted" if pasted else "ai"
    out["at"] = now_iso()
    return out


def _row(company: str) -> dict:
    from . import intel
    return intel._row(company)


def _save(company: str, **fields) -> None:
    from . import intel
    intel._save(company, **fields)


def save_funding(company: str, info: dict) -> None:
    row = _row(company)
    f = row.get("funding") or {}
    f[info["source"]] = info
    _save(company, funding=f, funding_at=now_iso())


# ---- the assessment --------------------------------------------------------------------

def _money(n) -> str:
    if not n:
        return "?"
    return f"${n / 1e9:.1f}B" if n >= 1e9 else (f"${n / 1e6:.0f}M" if n >= 1e6 else f"${n:,.0f}")


def _series_stage(series: str, valuation) -> str | None:
    s = (series or "").lower()
    if valuation and valuation >= 1e9:
        return "late"
    if re.search(r"pre-?seed|seed|angel|series a\b|series b\b", s):
        return "early"
    if re.search(r"series [cd]\b", s):
        return "growth"
    if re.search(r"series [e-k]\b|pre-?ipo|growth equity|late", s):
        return "late"
    return None


def assess(company: str, cfg: Config) -> dict:
    """Combine every source into one stage call, with the evidence behind it."""
    from . import intel
    row = _row(company)
    sec = row.get("sec") or {}
    sig = sec_signals(sec.get("profile") or {})
    funding = row.get("funding") or {}
    fund = funding.get("pasted") or funding.get("ai") or {}
    ev: list[dict] = []
    stage, why = None, ""
    if sig.get("stage"):
        stage, why = sig["stage"], sig["why"]
        ev.append({"source": "sec", "text": sig["why"]})
    elif sig.get("why"):
        ev.append({"source": "sec", "text": sig["why"]})
    acq = (fund.get("acquired") or {})
    if not stage and acq.get("by"):
        stage, why = "acquired", f"acquired by {acq['by']}" + (f" ({acq['date']})" if acq.get("date") else "")
        ev.append({"source": fund.get("source", "ai"), "text": why})
    lr = fund.get("last_round") or {}
    if lr.get("series"):
        ev.append({"source": fund.get("source", "ai"),
                   "text": f"last round {lr.get('series')}" + (f", {lr['date']}" if lr.get("date") else "")
                           + (f", raised {_money(lr.get('amount_usd'))}" if lr.get("amount_usd") else "")
                           + (f", valued at {_money(lr.get('post_money_usd'))}" if lr.get("post_money_usd") else "")})
    if fund.get("total_raised_usd"):
        ev.append({"source": fund.get("source", "ai"), "text": f"{_money(fund['total_raised_usd'])} raised in total"})
    if fund.get("public", {}).get("is_public") and not stage:
        stage, why = "public", f"listed as {fund['public'].get('ticker') or 'a public company'} (AI recall)"
        ev.append({"source": "ai", "text": why})
    if not stage:
        s = _series_stage(lr.get("series"), lr.get("post_money_usd"))
        if s:
            stage, why = s, f"latest round {lr.get('series')}" + (f" at {_money(lr.get('post_money_usd'))}" if lr.get("post_money_usd") else "")
        elif fund.get("stage_guess") in STAGES and fund.get("stage_guess") != "unknown":
            stage, why = fund["stage_guess"], "AI estimate from what it knows"
    for sg in fund.get("ipo_signals") or []:
        if fund.get("source", "ai") == "ai" and PREDICTIVE.search(sg or ""):
            continue                      # a forecast in the model's voice is not evidence
        ev.append({"source": fund.get("source", "ai"), "text": sg})
    for n in (row.get("news") or [])[:12]:
        if set(n.get("flags") or []) & {"funding", "acquisition", "layoffs"} or re.search(r"\bipo\b|go(ing)? public", n.get("title", ""), re.I):
            ev.append({"source": "news", "text": n["title"], "link": n.get("link")})
    stage = stage or "unknown"

    notes = []
    year = None
    m = re.match(r"(\d{4})", str(lr.get("date") or ""))
    if m:
        year = int(m.group(1))
    if stage in ("early", "growth", "late") and year:
        age = datetime.now().year - year
        if year in (2021, 2022) and lr.get("post_money_usd"):
            notes.append("Its latest price was set in 2021–22, when private valuations were unusually high. Some "
                         "companies priced then later raised or sold for less; the low scenario below covers that case.")
        if age >= 3:
            notes.append(f"No new round found in {age} years. That alone does not say why.")
    if stage == "late":
        notes.append("Late-stage shares are priced higher than in earlier rounds. Whether or when an exit happens "
                     "is unknown; the scenarios below show a range for each year.")
    if stage == "ipo_filed":
        notes.append("IPO paperwork is on file. Filings can be delayed or withdrawn, grants made at this point are "
                     "often priced near the planned offering price, and a lock-up usually applies after listing.")
    if stage == "acquired":
        notes.append("Owned by a buyer or private-equity firm. Equity, where offered, is often a long-term incentive "
                     "plan tied to the owner's next sale.")
    fam = (sec.get("fundamentals") or {})
    if stage in ("public", "recent_ipo") and fam:
        if fam.get("revenue_growth") is not None:
            notes.append(f"Revenue grew {fam['revenue_growth'] * 100:.0f}% last year (10-K).")
        if fam.get("sbc_pct") is not None:
            notes.append(f"Stock-based pay is {fam['sbc_pct'] * 100:.0f}% of revenue.")
        if fam.get("dilution_per_year") is not None:
            notes.append(f"Diluted share count changes {fam['dilution_per_year'] * 100:+.1f}% a year.")
    v = intel.velocity(company)
    if v.get("se_roles"):
        ev.append({"source": "history", "text": f"{v['se_roles']} matching postings seen by Headstart"})
    a = assumptions(cfg)
    st = a["stages"].get(stage, {})
    return {"company": company, "stage": stage, "stage_text": STAGE_TEXT[stage], "why": why, "evidence": ev,
            "notes": notes, "ticker": sig.get("ticker") or (fund.get("public") or {}).get("ticker") or "",
            "liquidity_5y": liquidity_range(st.get("liquidity_5y")), "sec": sig, "fundamentals": fam,
            "funding": fund, "market": row.get("market") or {}, "updated": {
                "sec": row.get("sec_at"), "funding": row.get("funding_at"), "market": row.get("market_at")}}


def refresh(company: str, cfg: Config, engine=None, force: bool = False) -> dict:
    row = _row(company)
    days = float((cfg.get("equity") or {}).get("max_age_days", 30))
    stale = lambda at: force or not at or (age_minutes(at) or 0) > days * 1440
    if stale(row.get("sec_at")):
        try:
            ent = find_entity(company, cfg)
            sec = {"entity": ent}
            if ent:
                sec["profile"] = sec_profile(ent["cik"], cfg)
                if sec["profile"].get("tickers"):
                    try:
                        sec["fundamentals"] = fundamentals(ent["cik"], cfg)
                    except Exception as e:
                        log.info("fundamentals for %s: %s", company, e)
            _save(company, sec=sec, sec_at=now_iso())
        except Exception as e:
            log.info("SEC lookup for %s failed: %s", company, e)
    if engine is not None and stale((row.get("funding") or {}).get("ai", {}).get("at")):
        save_funding(company, recall_funding(company, engine, cfg))
    a = assess(company, cfg)
    if a["ticker"] and (force or not row.get("market_at") or (age_minutes(row["market_at"]) or 0) > 1440):
        try:
            pts = prices(a["ticker"], cfg)
            if pts:
                _save(company, market={"ticker": a["ticker"], **price_stats(pts)}, market_at=now_iso())
        except Exception as e:
            log.info("prices for %s: %s", a["ticker"], e)
    return assess(company, cfg)


def set_market(company: str, ticker: str, price: float | None) -> None:
    m = _row(company).get("market") or {}
    m.update(ticker=ticker.upper().strip() or m.get("ticker", ""))
    if price:
        m.update(last=price, last_date=now_iso()[:10], manual=True)
    _save(company, market=m, market_at=now_iso())


def queue_auto(cfg: Config) -> int:
    from . import intel
    if not (cfg.get("equity") or {}).get("auto", True) or not (cfg.get("features") or {}).get("equity"):
        return 0
    n = 0
    for company in intel.companies_in_play()[:40]:
        row = db.q1("SELECT funding_at FROM company_intel WHERE key=?", (intel.key(company),))
        if row and row.get("funding_at"):
            continue
        jid = db.scalar("SELECT id FROM jobs WHERE company=? AND status<>'filtered' ORDER BY id DESC LIMIT 1", (company,))
        if jid and db.enqueue("equity", jid, priority=4, payload={"company": company}):
            n += 1
    return n


# ---- calculators -------------------------------------------------------------------------

Z = {"low": -1.2816, "mid": 0.0, "high": 1.2816}   # 10th, 50th, 90th percentile


def vested(t: float, years: float = 4, cliff_months: int = 12) -> float:
    if t * 12 < cliff_months:
        return 0.0
    return min(1.0, t / years)


def drift(stats: dict, a: dict) -> float:
    lr = a["public"]["long_run_return"]
    hist = stats.get("cagr_5y") if stats.get("cagr_5y") is not None else stats.get("cagr_3y")
    if hist is None:
        return lr
    w = a["public"]["shrink"]
    return max(-0.2, min(0.25, w * lr + (1 - w) * hist))


def rsu_scenarios(grant_value: float, price: float, cfg: Config, stats: dict | None = None, years: int = 5,
                  vest_years: float = 4, cliff_months: int = 12, refresh_per_year: float = 0) -> dict:
    """A public-company RSU grant (plus yearly refreshers) valued at years 1..N in three price paths."""
    a = assumptions(cfg)
    stats = stats or {}
    sigma = stats.get("volatility") or a["public"]["default_volatility"]
    mu = drift(stats, a)
    grants = [(0, grant_value)] + [(y, refresh_per_year) for y in range(1, years) if refresh_per_year]
    rows = []
    for t in range(1, years + 1):
        row = {"year": t}
        for name, z in Z.items():
            factor = math.exp((mu - sigma ** 2 / 2) * t + z * sigma * math.sqrt(t))
            total = 0.0
            for g_year, value in grants:
                if t <= g_year:
                    continue
                shares = value / price      # refreshers are sized at today's price as a simplification
                total += shares * vested(t - g_year, vest_years, cliff_months) * price * factor
            row[name] = round(total)
        row["flat"] = round(sum(v * vested(t - gy, vest_years, cliff_months) for gy, v in grants if t > gy))
        rows.append(row)
    return {"rows": rows, "sigma": sigma, "mu": round(mu, 3), "price_now": price,
            "basis": "the stock's own history" if stats.get("volatility") else "a typical software stock"}


def option_scenarios(shares: float, strike: float, price: float, stage: str, cfg: Config, years: int = 5,
                     vest_years: float = 4, cliff_months: int = 12, kind: str = "options") -> dict:
    """Private-company options (or RSUs) if an exit happens at year t, in three outcomes."""
    a = assumptions(cfg)
    st = a["stages"].get(stage) or a["stages"].get("growth") or {"exit_multiples": [0.3, 1.0, 3.0],
                                                              "liquidity_5y": [0.15, 0.35]}
    mults = dict(zip(("low", "mid", "high"), st["exit_multiples"]))
    d = float(a["dilution_per_year"])
    rows = []
    for t in range(1, years + 1):
        v = vested(t, vest_years, cliff_months) * shares
        row = {"year": t, "vested": round(v)}
        for name, m in mults.items():
            px = price * m * (1 - d) ** t
            per = max(0.0, px - strike) if kind == "options" else px
            row[name] = round(v * per)
        row["exercise_cost"] = round(v * strike) if kind == "options" else 0
        rows.append(row)
    target = float(a["target_payout"])
    full = shares * vested(min(years, vest_years), vest_years, cliff_months)
    need_px = target / full + (strike if kind == "options" else 0) if full else None
    need_mult = need_px / (price * (1 - d) ** vest_years) if need_px and price else None
    return {"rows": rows, "multiples": mults, "liquidity_5y": liquidity_range(st.get("liquidity_5y")), "dilution": d,
            "target": target, "need_price": need_px and round(need_px, 2), "need_multiple": need_mult and round(need_mult, 1),
            "label": st.get("label") or STAGE_TEXT.get(stage, stage)}


def needed_public(target: float, grant_value: float, price: float, years: float = 4) -> dict:
    shares = grant_value / price if price else 0
    if not shares:
        return {}
    px = target / shares
    return {"price": round(px, 2), "multiple": round(px / price, 1),
            "cagr": round((px / price) ** (1 / years) - 1, 3)}


def fan_chart(rows: list[dict], w: int = 420, h: int = 200) -> dict:
    """SVG coordinates for a low/mid/high band chart (year 0 at the left)."""
    top = max([r["high"] for r in rows] + [r.get("flat", 0) for r in rows] + [1])
    pad_l, pad_b, pad_t = 50, 24, 10
    x = lambda t: pad_l + (w - pad_l - 10) * t / len(rows)
    y = lambda v: pad_t + (h - pad_t - pad_b) * (1 - v / top)
    pts = lambda key: [(x(0), y(0))] + [(x(r["year"]), y(r[key])) for r in rows]
    fmt = lambda ps: " ".join(f"{a:.1f},{b:.1f}" for a, b in ps)
    band = fmt(pts("high") + list(reversed(pts("low"))))
    ticks = []
    for i in range(5):
        v = top * i / 4
        ticks.append({"y": round(y(v), 1), "label": (f"${v / 1e6:.1f}M" if v >= 1e6 else f"${v / 1e3:.0f}k")})
    return {"w": w, "h": h, "band": band, "mid": fmt(pts("mid")), "flat": fmt(pts("flat")) if "flat" in rows[0] else "",
            "ticks": ticks, "years": [{"x": round(x(r["year"]), 1), "label": f"Y{r['year']}"} for r in rows],
            "left": pad_l, "bottom": h - pad_b}
