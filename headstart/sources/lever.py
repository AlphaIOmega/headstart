from __future__ import annotations

import httpx

from ..util import html_to_text, to_iso
from . import Posting

BASE = "https://api.lever.co/v0/postings"


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    r = await client.get(f"{BASE}/{board}", params={"mode": "json"},
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):          # unknown site answers 200/404 with an error object
        raise ValueError(f"lever: {data.get('error') if isinstance(data, dict) else 'bad response'}")
    return [_posting(j, board, company) for j in data]


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    r = await client.get(f"{BASE}/{board}/{native_id}", timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    p = _posting(r.json(), board, "")
    return {"description": p.description, "location": p.location, "comp": p.comp,
            "comp_min": p.comp_min, "comp_max": p.comp_max, "posted_at": p.posted_at,
            "workplace": p.workplace}


def _posting(j: dict, board: str, company: str) -> Posting:
    cats = j.get("categories") or {}
    locs = cats.get("allLocations") or ([cats["location"]] if cats.get("location") else [])
    workplace = (j.get("workplaceType") or "").lower() or None
    if workplace in ("unspecified", ""):
        workplace = None
    comp, lo, hi = _comp(j.get("salaryRange"))
    return Posting(
        source="lever", board=board, native_id=j.get("id", ""), company=company or board,
        title=(j.get("text") or "").strip(),
        location="; ".join(dict.fromkeys(l.strip() for l in locs if l)) or None,
        remote=True if workplace == "remote" else None,
        workplace=workplace, country=j.get("country"),
        url=j.get("hostedUrl"), apply_url=j.get("applyUrl") or j.get("hostedUrl"),
        description=_description(j),
        department=cats.get("department") or cats.get("team"),
        comp=comp, comp_min=lo, comp_max=hi,
        posted_at=to_iso(j.get("createdAt")),
    )


def _description(j: dict) -> str:
    parts = [j.get("descriptionPlain") or html_to_text(j.get("description"))]
    for block in j.get("lists") or []:
        parts.append((block.get("text") or "").strip())
        parts.append(html_to_text("<ul>" + (block.get("content") or "") + "</ul>"))
    parts.append(j.get("additionalPlain") or html_to_text(j.get("additional")))
    if j.get("salaryDescriptionPlain"):
        parts.append(j["salaryDescriptionPlain"])
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def _comp(sr: dict | None):
    if not sr or not sr.get("max"):
        return None, None, None
    lo, hi = int(sr.get("min") or 0), int(sr["max"])
    cur = sr.get("currency") or "USD"
    interval = (sr.get("interval") or "").lower()
    text = f"{lo:,}–{hi:,} {cur}" + (f" {interval}" if interval else "")
    if cur != "USD" or "hour" in interval or hi < 1000:
        return text, None, None
    return text, lo, hi
