from __future__ import annotations

import re

import httpx

from ..util import html_to_text, to_iso
from . import Posting

BASE = "https://api.ashbyhq.com/posting-api/job-board"


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    r = await client.get(f"{BASE}/{board}", params={"includeCompensation": "true"},
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    data = r.json()
    if "jobs" not in data:
        raise ValueError("ashby: no 'jobs' in response")
    return [_posting(j, board, company) for j in data["jobs"] if j.get("isListed", True)]


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    # Ashby has no single-posting endpoint; the list already carries full descriptions.
    for p in await fetch_list(client, board, "", cfg):
        if p.native_id == native_id:
            return {"description": p.description, "location": p.location, "comp": p.comp,
                    "comp_min": p.comp_min, "comp_max": p.comp_max, "posted_at": p.posted_at,
                    "workplace": p.workplace}
    return {}


def _posting(j: dict, board: str, company: str) -> Posting:
    locs = [j.get("location")] + [s.get("location") for s in (j.get("secondaryLocations") or [])]
    locs = list(dict.fromkeys(l.strip() for l in locs if l))
    addr = ((j.get("address") or {}).get("postalAddress") or {})
    workplace = (j.get("workplaceType") or "").lower() or None
    comp, lo, hi = _comp(j.get("compensation"))
    return Posting(
        source="ashby", board=board, native_id=j.get("id", ""), company=company or board,
        title=(j.get("title") or "").strip(),
        location="; ".join(locs) or None,
        # isRemote is set on hybrid roles too, so only a "remote" workplace type counts.
        remote=True if workplace == "remote" else None,
        workplace=workplace,
        country=addr.get("addressCountry"),
        url=j.get("jobUrl"), apply_url=j.get("applyUrl") or j.get("jobUrl"),
        description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
        department=j.get("department") or j.get("team"),
        comp=comp, comp_min=lo, comp_max=hi,
        posted_at=to_iso(j.get("publishedAt")),
    )


def _comp(c: dict | None):
    if not c:
        return None, None, None
    text = c.get("scrapeableCompensationSalarySummary") or c.get("compensationTierSummary")
    if not text:
        return None, None, None
    lo = hi = None
    if "$" in text and not re.search(r"hour|/hr", text, re.I):
        nums = [_num(m) for m in re.findall(r"\$\s?([\d,.]+\s?[kK]?)", text)]
        nums = [n for n in nums if n and n >= 20000]
        if nums:
            lo, hi = min(nums), max(nums)
    return text, lo, hi


def _num(s: str) -> int | None:
    s = s.strip().replace(",", "")
    mult = 1000 if s[-1:] in "kK" else 1
    try:
        return int(float(s.rstrip("kK ")) * mult)
    except ValueError:
        return None
