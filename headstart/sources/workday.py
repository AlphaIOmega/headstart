"""Workday career sites, through the same JSON endpoint the public site uses.

Board token: "host|tenant|site", e.g. "acme.wd5.myworkdayjobs.com|acme|External".
Workday is unofficial and only reports a coarse age ("Posted Today"), so postings from
here carry posted_precise=False and the first-seen time is what the clock runs on.
"""
from __future__ import annotations

import re
from datetime import timedelta

import httpx

from ..config import search_terms
from ..util import html_to_text, now, to_iso
from . import BoardDown, Listing, Posting, search_scope


def split_board(board: str) -> tuple[str, str, str]:
    host, tenant, site = board.split("|")
    return host, tenant, site


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    host, tenant, site = split_board(board)
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    seen: dict[str, Posting] = {}
    truncated = False
    terms = search_terms(cfg)
    # Workday boards can hold thousands of jobs, so search instead of listing everything.
    for term in terms:
        offset, total = 0, 0
        while offset < 100:
            r = await client.post(url, json={"limit": 20, "offset": offset, "searchText": term,
                                             "appliedFacets": {}},
                                  headers={"Accept": "application/json"},
                                  timeout=cfg["scan"]["timeout_seconds"])
            data = _json(r, host)
            items = data.get("jobPostings") or []
            for j in items:
                path = j.get("externalPath") or ""
                if not path or path in seen:
                    continue
                seen[path] = Posting(
                    source="workday", board=board, native_id=path, company=company or tenant,
                    title=(j.get("title") or "").strip(),
                    location=j.get("locationsText"),
                    url=f"https://{host}/{site}{path}", apply_url=f"https://{host}/{site}{path}",
                    posted_at=_coarse_date(j.get("postedOn")), posted_precise=False,
                )
            offset += len(items)
            total = max(total, int(data.get("total") or 0))
            if len(items) < 20 or offset >= total:
                break
        if total > offset:
            truncated = True              # more matches than Headstart reads; the rest were not seen
    return Listing(seen.values(), complete=not truncated, scope=search_scope(terms),
                   note="more matches than the first 100 for a search term" if truncated else "")


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    host, tenant, site = split_board(board)
    r = await client.get(f"https://{host}/wday/cxs/{tenant}/{site}{native_id}",
                         headers={"Accept": "application/json"},
                         timeout=cfg["scan"]["timeout_seconds"])
    info = _json(r, host).get("jobPostingInfo") or {}
    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
    out = {
        "description": html_to_text(info.get("jobDescription")),
        "location": "; ".join(dict.fromkeys(l for l in locs if l)) or None,
    }
    if info.get("startDate"):
        out["posted_at"] = to_iso(info["startDate"])
    if info.get("externalUrl"):
        out["url"] = out["apply_url"] = info["externalUrl"]
    remote = (info.get("remoteType") or "").lower()
    if remote:
        out["workplace"] = "remote" if "remote" in remote else ("hybrid" if "hybrid" in remote else None)
    return out


def _json(r: httpx.Response, host: str) -> dict:
    """The response's JSON, or BoardDown when Workday sent its maintenance page instead. During a data-centre
    outage Workday first answers 521, then redirects every request to static.community.workday.com/
    maintenance-page.html; followed, that is a 200 HTML page, which used to surface as a JSONDecodeError and
    read as a moved board (one "failed 8 scans" push per board, 2026-11-14)."""
    r.raise_for_status()
    if r.url.host != host or "maintenance" in r.url.path.lower():
        raise BoardDown(f"Workday is down for maintenance (redirected to {r.url.host}{r.url.path})")
    try:
        return r.json()
    except ValueError:
        if "html" in (r.headers.get("content-type") or "").lower() and "workday is currently unavailable" in r.text.lower():
            raise BoardDown("Workday is down for maintenance (its 'currently unavailable' page)") from None
        raise


def _coarse_date(text: str | None) -> str | None:
    if not text:
        return None
    t = text.lower()
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)\+?\s+day", t)
        if not m:
            return None
        days = int(m.group(1))
    return to_iso(now() - timedelta(days=days))
