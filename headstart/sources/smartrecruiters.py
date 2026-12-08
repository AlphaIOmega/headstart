from __future__ import annotations

import httpx

from ..util import html_to_text, to_iso
from . import Listing, Posting

BASE = "https://api.smartrecruiters.com/v1/companies"


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    out: list[Posting] = []
    offset, total_found = 0, 0
    while offset < 1000:
        r = await client.get(f"{BASE}/{board}/postings", params={"limit": 100, "offset": offset},
                             timeout=cfg["scan"]["timeout_seconds"])
        r.raise_for_status()
        data = r.json()
        content = data.get("content") or []
        for j in content:
            loc = j.get("location") or {}
            place = ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
            country = (loc.get("country") or "").upper()
            remote = bool(loc.get("remote"))
            text = place or (loc.get("fullLocation") or "")
            if country and country != "US":
                text = f"{text}, {country}".strip(", ")
            elif country == "US":
                text = f"{text}, United States".strip(", ")
            if remote:
                text = f"Remote - {text}" if text else "Remote"
            out.append(Posting(
                source="smartrecruiters", board=board, native_id=str(j.get("id")),
                company=company or (j.get("company") or {}).get("name") or board,
                title=(j.get("name") or "").strip(),
                location=text or None, remote=remote or None,
                workplace="remote" if remote else ("hybrid" if loc.get("hybrid") else None),
                country=country or None,
                url=f"https://jobs.smartrecruiters.com/{board}/{j.get('id')}",
                apply_url=f"https://jobs.smartrecruiters.com/{board}/{j.get('id')}",
                department=(j.get("department") or {}).get("label"),
                posted_at=to_iso(j.get("releasedDate")),
            ))
        offset += len(content)
        total_found = int(data.get("totalFound") or 0)
        if not content or offset >= total_found:
            break
    return Listing(out, complete=offset >= total_found or not out, note="" if offset >= total_found else "stopped at 1,000 postings")


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    r = await client.get(f"{BASE}/{board}/postings/{native_id}",
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    j = r.json()
    sections = ((j.get("jobAd") or {}).get("sections") or {})
    parts = []
    for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
        s = sections.get(key) or {}
        if s.get("text"):
            parts.append((s.get("title") or "").strip() + "\n" + html_to_text(s["text"]))
    out = {"description": "\n\n".join(parts), "posted_at": to_iso(j.get("releasedDate"))}
    if j.get("postingUrl"):
        out["url"] = j["postingUrl"]
    if j.get("applyUrl"):
        out["apply_url"] = j["applyUrl"]
    return out
