"""Find which applicant-tracking system a company posts on, and its board token.

Two strategies, in order:
  1. Read the company's careers page and look for links to a known ATS.
  2. Probe each ATS with slug variants of the company name, and confirm the board
     really belongs to that company before trusting it.
"""
from __future__ import annotations

import asyncio
import logging
import re

import httpx

log = logging.getLogger(__name__)

_GH_PATTERNS = [
    re.compile(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board/?(?:js)?\?for=)?([A-Za-z0-9_-]+)", re.I),
    re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)", re.I),
    re.compile(r"greenhouse\.io/embed/job_(?:board|app)(?:/js)?\?(?:[^\"'\s]*&)?for=([A-Za-z0-9_-]+)", re.I),
]
_LEVER = re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_.-]+)", re.I)
_ASHBY = re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", re.I)
_SMART = re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I)
_WORKDAY = re.compile(
    r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)", re.I)
_RIPPLING = re.compile(r"ats\.rippling\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)", re.I)
_BAMBOO = re.compile(r"([a-z0-9-]+)\.bamboohr\.com", re.I)
_WORKABLE = re.compile(r"apply\.workable\.com/([a-z0-9-]+)", re.I)
_UKG = re.compile(r"(recruiting2?\.ultipro\.com)/([A-Za-z0-9]+)/JobBoard/([0-9a-f-]{36})", re.I)
_OTHER_ATS = {
    "icims": re.compile(r"[a-z0-9-]+\.icims\.com", re.I),
    "jobvite": re.compile(r"jobs\.jobvite\.com/[a-z0-9-]+", re.I),
    "paylocity": re.compile(r"recruiting\.paylocity\.com", re.I),
    "dayforce": re.compile(r"jobs\.dayforcehcm\.com", re.I),
    "eightfold": re.compile(r"[a-z0-9-]+\.eightfold\.ai", re.I),
    "phenom": re.compile(r"cdn\.phenompeople\.com", re.I),
    "kula": re.compile(r"careers\.kula\.ai", re.I),
    "successfactors": re.compile(r"successfactors\.(?:com|eu)", re.I),
    "oracle": re.compile(r"oraclecloud\.com/hcmUI", re.I),
    "teamtailor": re.compile(r"[a-z0-9-]+\.teamtailor\.com", re.I),
    "gem": re.compile(r"jobs\.gem\.com/[a-z0-9-]+", re.I),
}
_JUNK_TOKENS = {"embed", "v1", "boards", "jobs", "job_board", "js", "api", "www"}


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def slugs(name: str, extra: list[str] | None = None) -> list[str]:
    base = re.sub(r"\(.*?\)", "", name).strip().lower()
    base = re.sub(r"[.,'’&]", "", base)
    words = base.split()
    out = [re.sub(r"[^a-z0-9_-]", "", v.lower()) for v in (extra or [])]
    variants = ["".join(words), "-".join(words)]
    for suffix in ("inc", "hq", "io", "labs", "software", "technologies", "learning"):
        if words and words[-1] == suffix and len(words) > 1:
            variants.append("".join(words[:-1]))
    for v in variants:
        v = re.sub(r"[^a-z0-9_-]", "", v)
        if len(v) >= 3 and v not in out:
            out.append(v)
    return [v for v in out if v]


def _names_match(company: str, other: str) -> bool:
    a, b = _key(re.sub(r"\(.*?\)", "", company)), _key(other)
    if not a or not b:
        return False
    return a in b or b in a


async def _get(client, url, **kw):
    try:
        return await client.get(url, timeout=kw.pop("timeout", 12), **kw)
    except Exception as e:
        log.debug("GET %s failed: %s", url, e)
        return None


async def check_greenhouse(client, token: str, company: dict | None) -> dict | None:
    r = await _get(client, f"https://boards-api.greenhouse.io/v1/boards/{token}")
    if r is None or r.status_code != 200:
        return None
    board_name = (r.json() or {}).get("name") or ""
    jr = await _get(client, f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
    jobs = (jr.json() or {}).get("jobs", []) if jr is not None and jr.status_code == 200 else []
    hit = {"source": "greenhouse", "board": token, "count": len(jobs), "board_name": board_name}
    if company is None:
        return hit
    name = company.get("name", "")
    if _key(_strip(name)) == _key(board_name):
        return hit
    urls = " ".join(j.get("absolute_url") or "" for j in jobs[:10])
    if _domain_in(company, urls) or (_names_match(name, board_name) and len(_key(board_name)) >= 6):
        return hit
    return None


async def check_lever(client, token: str, company: dict | None) -> dict | None:
    r = await _get(client, f"https://api.lever.co/v0/postings/{token}?mode=json")
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    hit = {"source": "lever", "board": token, "count": len(data)}
    if company is None:
        return hit
    texts = [(j.get("descriptionPlain") or "") + (j.get("additionalPlain") or "") for j in data[:6]]
    return hit if data and _mentions(company, texts) else None


async def check_ashby(client, token: str, company: dict | None) -> dict | None:
    r = await _get(client, f"https://api.ashbyhq.com/posting-api/job-board/{token}")
    if r is None or r.status_code != 200:
        return None
    try:
        jobs = (r.json() or {}).get("jobs")
    except ValueError:
        return None
    if jobs is None:
        return None
    hit = {"source": "ashby", "board": token, "count": len(jobs)}
    if company is None:
        return hit
    return hit if jobs and _mentions(company, [j.get("descriptionPlain") or "" for j in jobs[:6]]) else None


async def check_smartrecruiters(client, token: str, company: dict | None) -> dict | None:
    r = await _get(client, f"https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=1")
    if r is None or r.status_code != 200:
        return None
    data = r.json() or {}
    total = int(data.get("totalFound") or 0)
    if total == 0:        # SmartRecruiters answers 200 for any slug, so empty means unknown
        return None
    listed = ((data.get("content") or [{}])[0].get("company") or {}).get("name") or ""
    if company is not None and not _names_match(company.get("name", ""), listed):
        return None
    return {"source": "smartrecruiters", "board": token, "count": total, "board_name": listed}


async def check_rippling(client, token: str, company: dict | None = None) -> dict | None:
    r = await _get(client, f"https://api.rippling.com/platform/api/ats/v1/board/{token}/jobs")
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    return {"source": "rippling", "board": token, "count": len({j.get("uuid") for j in data})}


async def check_bamboohr(client, token: str, company: dict | None = None) -> dict | None:
    r = await _get(client, f"https://{token}.bamboohr.com/careers/list",
                   headers={"Accept": "application/json"})
    if r is None or r.status_code != 200:
        return None
    try:
        result = (r.json() or {}).get("result")
    except ValueError:
        return None
    if result is None:
        return None
    return {"source": "bamboohr", "board": token, "count": len(result)}


async def check_workable(client, token: str, company: dict | None = None) -> dict | None:
    r = await _get(client, f"https://apply.workable.com/api/v1/widget/accounts/{token}")
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json() or {}
    except ValueError:
        return None
    if "jobs" not in data:
        return None
    return {"source": "workable", "board": token, "count": len(data["jobs"]),
            "board_name": data.get("name") or ""}


async def check_ukg(client, host: str, tenant: str, board_id: str) -> dict | None:
    try:
        r = await client.post(f"https://{host}/{tenant}/JobBoard/{board_id}/JobBoardView/LoadSearchResults",
                              json={"opportunitySearch": {"Top": 1, "Skip": 0, "QueryString": "", "OrderBy": [],
                                                          "Filters": []}},
                              headers={"Accept": "application/json"}, timeout=12)
        data = r.json() if r.status_code == 200 else None
    except Exception:
        return None
    if not isinstance(data, dict) or "opportunities" not in data:
        return None
    return {"source": "ukg", "board": f"{host.lower()}|{tenant}|{board_id.lower()}", "count": int(data.get("totalCount") or 0)}


async def check_jibe(client, host: str) -> dict | None:
    """An iCIMS-hosted career site answers its own search endpoint with {"jobs": [...], "totalCount": n}."""
    r = await _get(client, f"https://{host}/api/jobs?limit=1", headers={"Accept": "application/json"})
    if r is None or r.status_code != 200:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list) or "totalCount" not in data:
        return None
    return {"source": "jibe", "board": host.lower(), "count": int(data.get("totalCount") or 0)}


async def check_workday(client, host: str, tenant: str, site: str) -> dict | None:
    try:
        r = await client.post(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                              json={"limit": 1, "offset": 0, "searchText": "", "appliedFacets": {}},
                              headers={"Accept": "application/json"}, timeout=12)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    try:
        total = int((r.json() or {}).get("total") or 0)
    except ValueError:
        return None
    return {"source": "workday", "board": f"{host}|{tenant}|{site}", "count": total}


def _strip(name: str) -> str:
    return re.sub(r"\(.*?\)", "", name).strip()


def _domain_in(company: dict, text: str) -> bool:
    d = (company.get("domain") or "").lower()
    return bool(d) and d in text.lower()


def _mentions(company: dict, texts: list[str]) -> bool:
    """True when the postings name the company (full name, squashed) or its domain."""
    key = _key(_strip(company.get("name", "")))
    blob = " ".join(texts)
    if _domain_in(company, blob):
        return True
    return len(key) >= 4 and key in _key(blob)


async def from_page(client, url: str, company: str | None) -> tuple[dict | None, str | None]:
    """Look for ATS links in a careers page. Returns (result, other_ats_name)."""
    r = await _get(client, url, timeout=15)
    if r is None or r.status_code >= 400:
        return None, None
    return await scan_text(client, str(r.url) + "\n" + r.text[:1_500_000], origin=str(r.url))


async def scan_text(client, text: str, origin: str = "") -> tuple[dict | None, str | None]:
    """Look for a job board Headstart can read among the addresses in `text` (a page's HTML, the
    links on it, the requests it made). Each candidate is confirmed against the board's live API.
    `origin` is the address the text came from. Returns (result, name of an unreadable system)."""
    for pat in _GH_PATTERNS:
        for tok in dict.fromkeys(m.group(1) for m in pat.finditer(text)):
            if tok.lower() in _JUNK_TOKENS:
                continue
            hit = await check_greenhouse(client, tok, None)
            if hit:
                return hit, None
    for tok in dict.fromkeys(m.group(1) for m in _LEVER.finditer(text)):
        hit = await check_lever(client, tok, None)
        if hit:
            return hit, None
    for tok in dict.fromkeys(m.group(1) for m in _ASHBY.finditer(text)):
        hit = await check_ashby(client, tok, None)
        if hit:
            return hit, None
    for key in dict.fromkeys((m.group(1).lower(), m.group(2).lower(), m.group(3)) for m in _WORKDAY.finditer(text)):
        tenant, wd, site = key
        hit = await check_workday(client, f"{tenant}.{wd}.myworkdayjobs.com", tenant, site)
        if hit:
            return hit, None
    for tok in dict.fromkeys(m.group(1) for m in _SMART.finditer(text)):
        hit = await check_smartrecruiters(client, tok, None)
        if hit:
            return hit, None
    for key in dict.fromkeys((m.group(1).lower(), m.group(2), m.group(3).lower()) for m in _UKG.finditer(text)):
        hit = await check_ukg(client, *key)
        if hit:
            return hit, None
    skip = {"www", "api", "app", "embed", "en-us", "support", "help"}
    for pat, check in ((_RIPPLING, check_rippling), (_WORKABLE, check_workable), (_BAMBOO, check_bamboohr)):
        for tok in dict.fromkeys(m.group(1) for m in pat.finditer(text)):
            if tok.lower() in skip:
                continue
            hit = await check(client, tok)
            if hit:
                return hit, None
    # iCIMS-hosted career sites live on the company's own host, so the page's own address is the candidate.
    host = re.sub(r"^https?://([^/?#]+).*$", r"\1", origin.strip()) if origin.startswith("http") else ""
    if host and re.search(r"icims\.com|jibe", text, re.I):
        hit = await check_jibe(client, host)
        if hit:
            return hit, None
    for name, pat in _OTHER_ATS.items():
        if pat.search(text):
            return None, name
    return None, None


async def verify(client, source: str, board: str) -> dict | None:
    """Confirm an explicit source/board pair answers on the live API."""
    if source == "workday":
        return await check_workday(client, *board.split("|"))
    if source == "ukg":
        return await check_ukg(client, *board.split("|"))
    if source == "jibe":
        return await check_jibe(client, board)
    check = {"greenhouse": check_greenhouse, "lever": check_lever, "ashby": check_ashby,
             "smartrecruiters": check_smartrecruiters, "rippling": check_rippling,
             "bamboohr": check_bamboohr, "workable": check_workable}.get(source)
    return await check(client, board, None) if check else None


async def resolve(company: dict, cfg, client: httpx.AsyncClient | None = None) -> dict:
    """Returns {"source","board","count",...} on success, else {"unresolved": reason}."""
    own = client is None
    if own:
        client = httpx.AsyncClient(follow_redirects=True,
                                   headers={"User-Agent": cfg["scan"]["user_agent"]})
    try:
        if company.get("source") and company.get("board"):
            hit = await verify(client, company["source"], company["board"])
            if hit:
                hit["via"] = "configured"
                return hit
            return {"unresolved": f"{company['source']}/{company['board']} did not answer"}

        other = None
        pages = [company["careers_url"]] if company.get("careers_url") else []
        if company.get("domain"):
            d = company["domain"]
            pages += [f"https://{d}/careers", f"https://www.{d}/careers", f"https://{d}/jobs",
                      f"https://careers.{d}"]
        for url in pages[:3]:
            hit, o = await from_page(client, url, company.get("name"))
            other = other or o
            if hit:
                hit["via"] = "careers page"
                return hit

        for slug in slugs(company.get("name", ""), company.get("slugs")):
            checks = await asyncio.gather(
                check_greenhouse(client, slug, company),
                check_ashby(client, slug, company),
                check_lever(client, slug, company),
                check_smartrecruiters(client, slug, company),
            )
            hits = [c for c in checks if c]
            if hits:
                best = max(hits, key=lambda h: h.get("count", 0))
                best["via"] = f"slug '{slug}'"
                return best
        return {"unresolved": f"uses {other} (not supported)" if other else "no supported board found"}
    finally:
        if own:
            await client.aclose()


def parse_job_url(url: str) -> dict | None:
    """Recognise a posting URL from a supported ATS → {source, board, native_id}."""
    m = re.search(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([A-Za-z0-9_-]+)/jobs/(\d+)", url)
    if m:
        return {"source": "greenhouse", "board": m.group(1), "native_id": m.group(2)}
    m = re.search(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_.-]+)/([0-9a-f-]{36})", url)
    if m:
        return {"source": "lever", "board": m.group(1), "native_id": m.group(2)}
    m = re.search(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)/([0-9a-f-]{36})", url)
    if m:
        return {"source": "ashby", "board": m.group(1), "native_id": m.group(2)}
    m = re.search(r"jobs\.smartrecruiters\.com/([A-Za-z0-9_-]+)/(\d+)", url)
    if m:
        return {"source": "smartrecruiters", "board": m.group(1), "native_id": m.group(2)}
    m = re.search(r"ats\.rippling\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)/jobs/([0-9a-f-]{36})", url)
    if m:
        return {"source": "rippling", "board": m.group(1), "native_id": m.group(2)}
    m = re.search(r"([a-z0-9-]+)\.bamboohr\.com/(?:careers|jobs)/(?:view\.php\?id=)?(\d+)", url)
    if m:
        return {"source": "bamboohr", "board": m.group(1), "native_id": m.group(2)}
    m = re.search(r"(recruiting2?\.ultipro\.com)/([A-Za-z0-9]+)/JobBoard/([0-9a-f-]{36})/OpportunityDetail\?opportunityId=([0-9a-f-]{36})", url, re.I)
    if m:
        return {"source": "ukg", "board": f"{m.group(1).lower()}|{m.group(2)}|{m.group(3).lower()}",
                "native_id": m.group(4)}
    m = re.search(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)(/job/[^?#]+)", url, re.I)
    if m:
        tenant, wd, site, path = m.groups()
        return {"source": "workday",
                "board": f"{tenant.lower()}.{wd.lower()}.myworkdayjobs.com|{tenant}|{site}",
                "native_id": path}
    return None
