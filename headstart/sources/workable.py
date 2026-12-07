from __future__ import annotations

import httpx

from ..util import html_to_text, to_iso
from . import Posting

BASE = "https://apply.workable.com/api/v1/widget/accounts"


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    r = await client.get(f"{BASE}/{board}", params={"details": "true"},
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    data = r.json()
    if "jobs" not in data:
        raise ValueError("workable: no 'jobs' in response")
    out = []
    for j in data["jobs"]:
        place = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
        remote = bool(j.get("telecommuting"))
        if remote:
            place = f"Remote - {place}" if place else "Remote"
        url = j.get("url") or j.get("shortlink")
        out.append(Posting(
            source="workable", board=board, native_id=str(j.get("shortcode") or j.get("code")),
            company=company or data.get("name") or board,
            title=(j.get("title") or "").strip(), location=place or None,
            remote=remote or None, workplace="remote" if remote else None, country=j.get("country"),
            url=url, apply_url=j.get("application_url") or url,
            description=html_to_text(j.get("description")) or None,
            department=j.get("department"),
            posted_at=to_iso(j.get("published_on") or j.get("created_at")),
        ))
    return out


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    for p in await fetch_list(client, board, "", cfg):
        if p.native_id == native_id:
            return {"description": p.description, "location": p.location, "posted_at": p.posted_at}
    return {}
