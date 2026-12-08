"""UKG Pro Recruiting (formerly UltiPro) job boards, through the JSON endpoint the public board uses.

Board token: "host|tenant|board id", e.g.
"recruiting.ultipro.com|ACM1000ACME|7fa075f6-bea5-4ca8-89d4-1daa62de4051".
"""
from __future__ import annotations

import json
import re

import httpx

from ..util import html_to_text, to_iso
from . import Listing, Posting


def split_board(board: str) -> tuple[str, str, str]:
    host, tenant, bid = board.split("|")
    return host, tenant, bid


def _base(board: str) -> str:
    host, tenant, bid = split_board(board)
    return f"https://{host}/{tenant}/JobBoard/{bid}"


def _place(locs: list[dict] | None) -> tuple[str | None, str | None]:
    names, country = [], None
    for loc in locs or []:
        a = loc.get("Address") or {}
        country = country or ((a.get("Country") or {}).get("Name"))
        text = (loc.get("LocalizedName") or "").strip() or ", ".join(
            x for x in (a.get("City"), (a.get("State") or {}).get("Code") if isinstance(a.get("State"), dict) else a.get("State")) if x)
        if text:
            names.append(text)
    return ("; ".join(dict.fromkeys(names)) or None), country


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    base, out, skip, total = _base(board), [], 0, 0
    while skip < 300:
        r = await client.post(f"{base}/JobBoardView/LoadSearchResults",
                              json={"opportunitySearch": {"Top": 100, "Skip": skip, "QueryString": "",
                                                          "OrderBy": [], "Filters": []}},
                              headers={"Accept": "application/json"}, timeout=cfg["scan"]["timeout_seconds"])
        r.raise_for_status()
        data = r.json() or {}
        items = data.get("opportunities") or []
        for o in items:
            oid, title = o.get("Id"), (o.get("Title") or "").strip()
            if not oid or not title:
                continue
            place, country = _place(o.get("Locations"))
            url = f"{base}/OpportunityDetail?opportunityId={oid}"
            out.append(Posting(source="ukg", board=board, native_id=str(oid), company=company, title=title,
                               location=place, country=country, url=url, apply_url=url,
                               department=o.get("JobCategoryName") or None, posted_at=to_iso(o.get("PostedDate"))))
        skip += len(items)
        total = int(data.get("totalCount") or 0)
        if not items or skip >= total:
            break
    return Listing(out, complete=skip >= total or not out, note="" if skip >= total else "stopped at 300 postings")


_DETAIL = re.compile(r"CandidateOpportunityDetail\((\{.*?\})\)\s*[,;)]", re.S)


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    r = await client.get(f"{_base(board)}/OpportunityDetail", params={"opportunityId": native_id},
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    m = _DETAIL.search(r.text)
    if not m:
        return {}
    try:
        d = json.loads(m.group(1))
    except ValueError:
        # The object is followed by more arguments; take the longest prefix that parses.
        try:
            d, _ = json.JSONDecoder().raw_decode(r.text[m.start(1):])
        except ValueError:
            return {}
    place, _ = _place(d.get("Locations"))
    return {"description": html_to_text(d.get("Description")) or None, "location": place,
            "department": d.get("JobCategoryName") or None, "posted_at": to_iso(d.get("PostedDate"))}
