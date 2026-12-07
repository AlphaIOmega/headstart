"""iCIMS-hosted career sites ("Jibe": careers.example.com/careers-home), through the JSON endpoint the
site's own search uses. Classic iCIMS portals (careers-example.icims.com) have no such endpoint and are
read as pages instead (sources/page.py).

Board token: the career site's host, e.g. "careers.docusign.com". The list carries the full description
and a real posting date, so no detail call is needed.
"""
from __future__ import annotations

import httpx

from ..config import search_terms
from ..util import html_to_text, to_iso
from . import Posting


def _posting(board: str, company: str, d: dict) -> Posting | None:
    slug, title = str(d.get("slug") or d.get("req_id") or "").strip(), (d.get("title") or "").strip()
    if not slug or not title:
        return None
    place = (d.get("location_name") or d.get("full_location") or d.get("short_location") or "").strip()
    body = "\n\n".join(html_to_text(d.get(k)) for k in ("description", "responsibilities", "qualifications") if d.get(k))
    cats = d.get("categories") or []
    return Posting(
        source="jibe", board=board, native_id=slug, company=company or board, title=title,
        location=place or None, country=(d.get("country") or None),
        workplace="remote" if "remote" in place.lower() else None,
        url=f"https://{board}/jobs/{slug}", apply_url=d.get("apply_url") or f"https://{board}/jobs/{slug}",
        description=body or None,
        department=(cats[0].get("name") if cats and isinstance(cats[0], dict) else None),
        posted_at=to_iso(d.get("posted_date")),
    )


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    seen: dict[str, Posting] = {}
    # These sites hold hundreds of jobs across the world, so search instead of listing everything.
    for term in search_terms(cfg):
        r = await client.get(f"https://{board}/api/jobs", params={"keywords": term, "limit": 100, "page": 1},
                             headers={"Accept": "application/json"}, timeout=cfg["scan"]["timeout_seconds"])
        r.raise_for_status()
        for j in (r.json() or {}).get("jobs") or []:
            p = _posting(board, company, j.get("data") or {})
            if p and p.native_id not in seen:
                seen[p.native_id] = p
    return list(seen.values())


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    r = await client.get(f"https://{board}/api/jobs", params={"keywords": native_id, "limit": 20, "page": 1},
                         headers={"Accept": "application/json"}, timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    for j in (r.json() or {}).get("jobs") or []:
        p = _posting(board, "", j.get("data") or {})
        if p and p.native_id == str(native_id):
            return {"description": p.description, "location": p.location, "posted_at": p.posted_at,
                    "department": p.department, "workplace": p.workplace}
    return {}
