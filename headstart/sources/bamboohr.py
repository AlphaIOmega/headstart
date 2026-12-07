from __future__ import annotations

import httpx

from ..util import html_to_text, to_iso
from . import Posting


def _base(board: str) -> str:
    return f"https://{board}.bamboohr.com/careers"


def _loc(j: dict) -> tuple[str | None, str | None]:
    loc = j.get("location") or {}
    ats = j.get("atsLocation") or {}
    city = loc.get("city") or ats.get("city")
    state = loc.get("state") or ats.get("state")
    country = loc.get("addressCountry") or ats.get("country")
    text = ", ".join(x for x in (city, state if state != city else None, country) if x)
    kind = str(j.get("locationType") or "")
    if kind == "1" or j.get("isRemote"):
        text = f"Remote - {text}" if text else "Remote"
    return text or None, {"0": "onsite", "1": "remote", "2": "hybrid"}.get(kind)


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    r = await client.get(f"{_base(board)}/list", headers={"Accept": "application/json"},
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    out = []
    for j in (r.json() or {}).get("result") or []:
        text, workplace = _loc(j)
        out.append(Posting(
            source="bamboohr", board=board, native_id=str(j.get("id")), company=company or board,
            title=(j.get("jobOpeningName") or "").strip(), location=text,
            remote=True if workplace == "remote" else None, workplace=workplace,
            url=f"{_base(board)}/{j.get('id')}", apply_url=f"{_base(board)}/{j.get('id')}",
            department=j.get("departmentLabel"),
        ))
    return out


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    r = await client.get(f"{_base(board)}/{native_id}/detail", headers={"Accept": "application/json"},
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    j = ((r.json() or {}).get("result") or {}).get("jobOpening") or {}
    text, workplace = _loc(j)
    out = {"description": html_to_text(j.get("description")), "location": text,
           "posted_at": to_iso(j.get("datePosted")), "workplace": workplace}
    if j.get("compensation"):
        out["comp"] = str(j["compensation"])
    return out
