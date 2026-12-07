"""Equity and company-stage output is ranges only: no single-number odds, no forecast, no advice."""
import re

import pytest
from fastapi.testclient import TestClient

from headstart import db, equity, intel, pay, pipeline
from headstart.llm import MockEngine
from headstart.util import iso_in
from headstart.web.app import make_app
from headstart.worker import Worker

# Phrases that turn a description into a forecast, a probability for this company, or a nudge to act.
BANNED = re.compile(
    r"rough chance|\bchance of\b|\bodds\b|1 in 10|\blikely\b|\bplausible\b|\bgreat\b|pre-?ipo|upside|"
    r"joining now|classic|good bet|\bexpected to\b|\bwill (ipo|go public|exit)\b|you should|we recommend|"
    r"worth joining|\bpredicts?\b(?! future)", re.I)
DISCLAIMER = re.compile(r"not predictions|not a forecast|do(es)? not predict|not financial advice|not odds", re.I)


def _funding(series="Series E", date="2023-05", post=2_000_000_000, **more):
    return {"source": "ai", "confidence": "medium", "stage_guess": "late",
            "last_round": {"series": series, "date": date, "amount_usd": 150_000_000, "post_money_usd": post},
            "total_raised_usd": 400_000_000, "investors": [], "public": {"is_public": False, "ticker": "", "exchange": ""},
            "acquired": {"by": "", "date": ""}, "ipo_signals": [], "notes": "", **more}


def _clean(text: str) -> str:
    """Drop the sentences whose whole job is to disclaim, then look for forecast wording in the rest."""
    return " ".join(s for s in re.split(r"(?<=[.:])\s+", text) if not DISCLAIMER.search(s))


@pytest.mark.parametrize("fund", [
    _funding(),                                                    # late
    _funding(series="Series A", post=None),                        # early
    _funding(series="Series C", post=None),                        # growth
    _funding(date="2021-06"),                                      # priced in the 2021-22 boom, no round since
    _funding(acquired={"by": "Thoma Bravo", "date": "2024"}),      # acquired
])
def test_stage_notes_describe_and_never_forecast(cfg, fund):
    equity.save_funding("Acme Health", fund)
    a = equity.assess("Acme Health", cfg)
    text = " ".join([a["stage_text"], a["why"], *a["notes"]])
    assert not BANNED.search(text), BANNED.search(text).group(0)
    assert not equity.PREDICTIVE.search(text)


def test_ipo_filed_note_is_a_description_not_a_nudge(cfg, monkeypatch):
    monkeypatch.setattr(equity, "sec_signals", lambda p: {"stage": "ipo_filed", "why": "IPO registration paperwork filed 2026-09-01"})
    a = equity.assess("Acme Health", cfg)
    text = " ".join(a["notes"])
    assert "delayed or withdrawn" in text and not BANNED.search(text) and not equity.PREDICTIVE.search(text)


def test_exit_share_is_always_a_pair_never_one_number(cfg):
    for stage in ("early", "growth", "late", "ipo_filed"):
        lo, hi = equity.option_scenarios(1000, 1.0, 5.0, stage, cfg)["liquidity_5y"]
        assert 0 <= lo < hi <= 1
    assert equity.liquidity_range(0.4) is None                     # a lone figure is not shown at all
    assert equity.liquidity_range([0.5, 0.3]) == [0.3, 0.5]
    assert equity.liquidity_range([0.2, 1.4]) is None and equity.liquidity_range("high") is None
    equity.save_funding("Acme Health", _funding())
    lo, hi = equity.assess("Acme Health", cfg)["liquidity_5y"]
    assert lo < hi


def test_scenarios_are_low_to_high_not_a_point(cfg):
    r = equity.rsu_scenarios(120000, 50, cfg)["rows"]
    o = equity.option_scenarios(20000, 4.0, 12.0, "late", cfg)["rows"]
    for row in r + o:
        assert {"low", "mid", "high"} <= set(row) and row["low"] <= row["mid"] <= row["high"]
    assert any(row["low"] < row["high"] for row in r) and any(row["low"] < row["high"] for row in o)


def test_ai_forecasts_are_dropped_from_the_evidence_but_dated_facts_stay(cfg):
    equity.save_funding("Acme Health", _funding(ipo_signals=[
        "Hired a CFO with IPO experience in 2025", "Likely to go public in 2027", "IPO expected to follow soon",
        "On track for a listing", "Confidential IPO filing reported in 2026"]))
    texts = [e["text"] for e in equity.assess("Acme Health", cfg)["evidence"]]
    assert "Hired a CFO with IPO experience in 2025" in texts and "Confidential IPO filing reported in 2026" in texts
    assert not any(equity.PREDICTIVE.search(t) for t in texts)
    equity.save_funding("Acme Health", {**_funding(ipo_signals=["Analysts say an IPO is likely in 2027"]), "source": "pasted"})
    assert "Analysts say an IPO is likely in 2027" in [e["text"] for e in equity.assess("Acme Health", cfg)["evidence"]]


def test_the_ai_is_told_to_report_and_not_forecast():
    from headstart.prompts_more import funding_prompt
    p = funding_prompt("Acme Health")
    assert "Do not forecast" in p and "good or bad bet" in p


def _equity_text(html: str) -> str:
    pane = html.split('data-pane="equity"', 1)[1].split("</section>", 1)[0] if 'data-pane="equity"' in html else html
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", pane))


@pytest.fixture()
def site(cfg, monkeypatch):
    monkeypatch.setattr(equity, "find_entity", lambda company, cfg: None)
    job_id = pipeline.add_manual(cfg, "https://example.com/j", "Acme Health", "Solutions Engineer", "Remote - US",
                                 "Run technical discovery and demos. Remote anywhere in the United States.")
    Worker(cfg, engine=MockEngine(cfg)).drain()
    db.update("jobs", job_id, {"status": "applied", "applied_at": iso_in(days=-3)})
    equity.save_funding("Acme Health", _funding())
    return TestClient(make_app(cfg)), intel.key("Acme Health"), job_id


@pytest.mark.parametrize("query", [
    "",                                                            # the stage card alone
    "?kind=options&shares=20000&strike=4&price=12",                # private options, the target needs a big multiple
    "?kind=options&shares=900000&strike=1&price=4",                # private options, the target needs a small multiple
    "?kind=rsu_private&shares=5000&price=30",
])
def test_company_equity_pane_reads_as_ranges(site, query):
    c, key, _ = site
    html = c.get(f"/company/{key}{query}").text
    text = _equity_text(html)
    assert "not financial advice" in text and "Ranges, not predictions" in text
    assert re.search(r"within 5 years: \d+–\d+%", text), "the exit share must be shown as a low–high pair"
    assert not re.search(r"within 5 years: \d+%", text)
    body = _clean(text)
    assert not BANNED.search(body), BANNED.search(body).group(0)
    pane = html.split('data-pane="equity"', 1)[1].split("</section>", 1)[0]
    for row in re.findall(r"<tr><td>\d+</td>.*?</tr>", pane, re.S):
        assert "<b>" not in row                                    # no scenario is singled out as the answer
    if "shares=" in query:
        assert "Low (" in text and "High (" in text and "scenarios above run from" in text


def test_public_rsu_table_and_offer_page_read_as_ranges(site, cfg, monkeypatch):
    c, key, job_id = site
    monkeypatch.setattr(equity, "sec_signals", lambda p: {"stage": "public", "ticker": "ACME",
                                                          "why": "files 10-K/10-Q reports; trades as ACME"})
    text = _equity_text(c.get(f"/company/{key}?kind=rsu&grant_value=120000&price=50").text)
    assert "Low path" in text and "High path" in text and "not odds for this stock" in text
    body = _clean(text)
    assert not BANNED.search(body), BANNED.search(body).group(0)
    monkeypatch.undo()
    monkeypatch.setattr(equity, "find_entity", lambda company, cfg: None)
    oid = pay.save_offer({"company": "Acme Health", "base": "120000", "eq_type": "options", "eq_shares": "20000",
                          "eq_strike": "4", "eq_price": "12", "job_id": str(job_id)})
    offer = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c.get(f"/pay/offer/{oid}").text))
    assert "Ranges, not predictions, and not financial advice" in offer
    eq = offer[offer.index("needs an exit") - 1500:offer.index("needs an exit") + 400]
    assert not BANNED.search(_clean(eq)), BANNED.search(_clean(eq)).group(0)


def test_companies_board_names_stages_without_promising_an_exit(site):
    c, _, _ = site
    text = re.sub(r"<[^>]+>", " ", c.get("/companies").text)
    assert "Late stage or IPO filed" in text and not re.search(r"pre-?ipo", text, re.I)
    assert "not predictions that an IPO or sale will happen" in text
