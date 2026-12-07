from __future__ import annotations

import httpx

from ..util import html_to_text, to_iso
from . import Posting

BASE = "https://api.rippling.com/platform/api/ats/v1/board"


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    r = await client.get(f"{BASE}/{board}/jobs", timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise ValueError("rippling: unexpected response")
    merged: dict[str, Posting] = {}
    for j in data:                       # one row per location, so the same job repeats
        uid = j.get("uuid")
        if not uid:
            continue
        loc = ((j.get("workLocation") or {}).get("label") or "").strip()
        if uid in merged:
            if loc and loc not in (merged[uid].location or ""):
                merged[uid].location = "; ".join(x for x in (merged[uid].location, loc) if x)
            continue
        merged[uid] = Posting(
            source="rippling", board=board, native_id=uid, company=company or board,
            title=(j.get("name") or "").strip(), location=loc or None,
            url=j.get("url"), apply_url=j.get("url"),
            department=(j.get("department") or {}).get("label"),
            posted_at=None,              # the list carries no date; detail has createdOn
        )
    return list(merged.values())


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    r = await client.get(f"{BASE}/{board}/jobs/{native_id}", timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    j = r.json()
    desc = j.get("description") or {}
    if isinstance(desc, dict):
        text = "\n\n".join(html_to_text(desc.get(k)) for k in ("role", "company") if desc.get(k))
    else:
        text = html_to_text(desc)
    out = {"description": text, "posted_at": to_iso(j.get("createdOn"))}
    locs = [l for l in (j.get("workLocations") or []) if isinstance(l, str)]
    if locs:
        out["location"] = "; ".join(dict.fromkeys(locs))
    for pr in j.get("payRangeDetails") or []:
        lo, hi = pr.get("rangeStart") or pr.get("min"), pr.get("rangeEnd") or pr.get("max")
        if hi and (pr.get("currency") or "USD") == "USD" and float(hi) >= 20000:
            out.update(comp=f"{int(lo or 0):,}–{int(hi):,} USD", comp_min=int(lo or 0), comp_max=int(hi))
            break
    return out
