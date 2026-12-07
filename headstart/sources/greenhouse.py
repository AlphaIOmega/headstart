from __future__ import annotations

import httpx

from ..util import html_to_text, to_iso
from . import Posting

BASE = "https://boards-api.greenhouse.io/v1/boards"


async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    # The light list (no ?content=true) stays small even on boards with hundreds of jobs.
    r = await client.get(f"{BASE}/{board}/jobs", timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        out.append(Posting(
            source="greenhouse", board=board, native_id=str(j["id"]),
            company=company or j.get("company_name") or board,
            title=(j.get("title") or "").strip(),
            location=((j.get("location") or {}).get("name") or "").strip() or None,
            url=j.get("absolute_url"), apply_url=j.get("absolute_url"),
            # updated_at moves on every edit, so it is never used as a posting date.
            posted_at=to_iso(j.get("first_published")),
        ))
    return out


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    r = await client.get(f"{BASE}/{board}/jobs/{native_id}",
                         params={"questions": "true", "pay_transparency": "true"},
                         timeout=cfg["scan"]["timeout_seconds"])
    r.raise_for_status()
    j = r.json()
    comp, lo, hi = parse_pay(j.get("pay_input_ranges") or [])
    offices = [o.get("location") or o.get("name") for o in (j.get("offices") or [])]
    depts = [d.get("name") for d in (j.get("departments") or []) if d.get("name")]
    return {
        "description": html_to_text(j.get("content")),
        "location": ((j.get("location") or {}).get("name") or "").strip() or None,
        "offices": [o for o in offices if o],
        "department": depts[0] if depts else None,
        "comp": comp, "comp_min": lo, "comp_max": hi,
        "questions": parse_questions(j.get("questions") or []),
        "posted_at": to_iso(j.get("first_published")),
    }


def parse_questions(raw: list[dict]) -> list[dict]:
    """Flatten Greenhouse's question list. The label lives on the question; each
    question has one or more fields (a file upload usually pairs with a textarea)."""
    out = []
    for q in raw:
        fields = q.get("fields") or []
        if not fields:
            continue
        f = fields[0]
        out.append({
            "id": f.get("name"),
            "label": (q.get("label") or "").strip(),
            "type": f.get("type"),
            "required": bool(q.get("required")),
            "options": [v.get("label") for v in (f.get("values") or []) if v.get("label")],
            "alt_ids": [x.get("name") for x in fields[1:] if x.get("name")],
        })
    return out


def parse_pay(ranges: list[dict]) -> tuple[str | None, int | None, int | None]:
    best = None
    for pr in ranges:
        try:
            lo = int(pr.get("min_cents") or 0) // 100
            hi = int(pr.get("max_cents") or 0) // 100
        except (TypeError, ValueError):
            continue
        if not hi:
            continue
        cur = pr.get("currency_type") or "USD"
        if best is None or (cur == "USD" and best[2] != "USD"):
            best = (lo, hi, cur, pr.get("title") or "")
    if not best:
        return None, None, None
    lo, hi, cur, title = best
    text = f"{lo:,}–{hi:,} {cur}" + (f" ({title})" if title else "")
    if cur != "USD" or hi < 1000:      # hourly or foreign ranges stay text-only
        return text, None, None
    return text, lo, hi
