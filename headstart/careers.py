"""Careers pages: the companies on the watch list that have no job board Headstart reads.

For each one, `investigate` works out the best way to check it, in this order:

  board    its careers page leads to a job board Headstart has an adapter for (the page links to it,
           redirects to it, or loads it with script) → watch that board like any other
  page     no known board, but the page itself lists jobs as links → read the page (sources/page.py)
  covered  its careers page is now another watched company's (an acquisition) → nothing more to do
  blocked  the site refuses automated visitors → the person looks themselves
  nothing  the page loads but shows no jobs Headstart can pick out → the person looks, or gives a better link

`plan` turns findings into changes to companies.yaml and `apply` writes them. A change is automatic only
when the evidence ties the board to the same company (same site, or the company's name in the board);
anything found on another company's site waits for a tap, and a run that would change more than
careers.max_auto_changes companies at once is held whole (see docs/risk-map-2026-11-13.md).

What cannot be automated is a short rota: each company is due for a look every careers.look_every_days.
"""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urljoin, urlsplit

import httpx

from . import db
from .config import Config, ConfigGuard, load_companies, save_companies
from .config import search_terms as config_search_terms
from .sources import SOURCE_NAMES, SOURCE_TEXT, page as pagesrc, resolver
from .util import age_minutes, now_iso

log = logging.getLogger(__name__)

AUTOMATIC = ("board", "page")
_LISTING_TEXT = re.compile(
    r"open (positions|roles|jobs)|(view|see|browse|explore|search|find) (all |our |open |current )?"
    r"(jobs|openings|positions|roles|opportunities|careers)|job (openings|search|listings|board)|"
    r"current openings|all jobs|join (us|our team|the )", re.I)
_LISTING_HREF = re.compile(
    r"/(jobs|openings|positions|job-search|search-jobs|open-positions|open-roles|opportunities|job-listings|"
    r"all-jobs|search-results|vacancies)(/|\?|$)|candidateportal|jobboard", re.I)
_ICIMS_HOST = re.compile(r"\b([a-z0-9-]+\.icims\.com)\b", re.I)
_PATHS = ("/careers", "/about/careers", "/company/careers", "/jobs", "/about-us/careers", "/careers/jobs")


def _key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)", "", s or "").lower())


def _site(host_or_url: str) -> str:
    """The registrable part of a host, roughly: "careers.example.com" → "example.com"."""
    host = urlsplit(host_or_url).netloc if "//" in host_or_url else host_or_url
    parts = host.lower().split(":")[0].split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "ac") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def same_company(company: dict, *where: str) -> bool:
    """True when one of the addresses (or board names) belongs to this company: its own site, or
    its name in the address ("careershub-shure.icims.com", "clearwateranalytics.wd1…")."""
    key, site = _key(company.get("name", "")), _site(company.get("domain") or "")
    for w in where:
        if not w:
            continue
        if site and "." in site and "//" in w and _site(w) == site:
            return True
        if len(key) >= 4 and key in _key(w):
            return True
    return False


def unreadable(cfg: Config) -> list[dict]:
    return [c for c in load_companies(cfg) if not (c.get("source") and c.get("board"))]


def start_urls(company: dict) -> list[str]:
    out = [company["careers_url"]] if company.get("careers_url") else []
    d = (company.get("domain") or "").strip().lower()
    if d:
        out += [f"https://{d}{p}" for p in _PATHS[:2]] + [f"https://www.{d}/careers", f"https://careers.{d}",
                                                         f"https://{d}{_PATHS[2]}", f"https://{d}{_PATHS[3]}"]
    return list(dict.fromkeys(out))


# ---- investigating one company ------------------------------------------------------------

def _listing_links(anchors: list[tuple[str, str]], base: str) -> list[str]:
    out = []
    for href, text in anchors:
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        url = urljoin(base, href)
        if not url.startswith("http") or pagesrc.canonical(url) == pagesrc.canonical(base):
            continue
        label = re.sub(r"\s+", " ", text or "").strip()
        if (len(label) <= 60 and _LISTING_TEXT.search(label)) or _LISTING_HREF.search(urlsplit(url).path + "?"):
            if url not in out and not re.search(r"/(login|signin|saved|alerts?)\b", url, re.I):
                out.append(url)
    return out


def _evidence(got: dict) -> str:
    """Everything a loaded page says about where its jobs live: its address, HTML, frames, links, requests."""
    parts = [got.get("final") or "", got.get("html") or ""]
    parts += got.get("frames") or []
    parts += got.get("requests") or []
    parts += [a[0] for a in (got.get("anchors") or []) if a[0]]
    return "\n".join(parts)[:4_000_000]


async def investigate(company: dict, cfg: Config, client: httpx.AsyncClient) -> dict:
    """Work out how this company's openings can be checked. Reads pages; writes nothing.

    → {"company", "kind", "source", "board", "jobs", "sample", "evidence", "detail", "same", "other"}"""
    name = company["name"]
    out = {"company": name, "kind": "nothing", "source": None, "board": None, "jobs": 0, "sample": "",
           "evidence": "", "detail": "", "same": False, "other": None}
    pages: list[dict] = []            # every page that loaded, for the "read the page itself" fallback
    refused, seen = "", set()

    async def plain(url: str) -> dict | None:
        nonlocal refused
        if pagesrc.canonical(url) in seen:
            return None
        seen.add(pagesrc.canonical(url))
        try:
            got = await pagesrc.load_static(client, url)
        except httpx.HTTPError:
            return None
        why = pagesrc.refusal(got["status"], got["html"])
        if why:
            refused = refused or f"{urlsplit(got['final']).netloc}: {why}"
            return None
        if got["status"] >= 400:
            return None
        seen.add(pagesrc.canonical(got["final"]))
        got["jobs"] = pagesrc._jobs_in(got, cfg)
        pages.append(got)
        return got

    down = ""                         # a board the page points to that is not answering right now

    async def board_in(got: dict) -> dict | None:
        nonlocal down
        text = _evidence(got)
        hit, other = await resolver.scan_text(client, text, origin=got["final"])
        out["other"] = out["other"] or other
        if hit:
            hit["evidence"] = got["final"]
        elif not down:
            down = await _board_down(client, text)
        return hit

    def found(hit: dict) -> dict:
        board_name = hit.get("board_name") or ""
        out.update(kind="board", source=hit["source"], board=hit["board"], jobs=hit.get("count") or 0,
                   evidence=hit["evidence"],
                   same=same_company(company, hit["evidence"], hit["board"], board_name),
                   detail=f"{SOURCE_TEXT.get(hit['source'], hit['source'])} board with {hit.get('count', '?')} open jobs")
        return out

    # 1. The careers page as plain HTML, then the pages its "open positions" links lead to.
    start = None
    for url in start_urls(company)[:7]:
        start = await plain(url)
        if start:
            break
    if start:
        hit = await board_in(start)
        if hit:
            return found(hit)
        for url in _listing_links(pagesrc.anchors_from_html(start["html"]), start["final"])[:5]:
            got = await plain(url)
            if got:
                hit = await board_in(got)
                if hit:
                    return found(hit)

    # 2. Pages that draw their list with script: load in headless Chromium and watch what they call.
    #    Skipped when a plain page already lists jobs, and never used to get past a refusal.
    if max((len(p["jobs"]) for p in pages), default=0) < 3 and (start or not refused):
        first = start["final"] if start else (start_urls(company) or [""])[0]
        # The careers page itself, then the "open positions" pages that came back empty as plain HTML.
        targets = [first] + [p["final"] for p in pages[1:] if not p["jobs"]][:2]
        rendered_pages = []
        for target in [t for t in targets if t]:
            try:
                got = await pagesrc.load_rendered(target, cfg)
            except pagesrc.NeedsBrowser as e:
                out["detail"] = str(e)
                break
            except Exception as e:
                log.debug("could not render %s: %s", target, e)
                continue
            why = pagesrc.refusal(got["status"], got["html"])
            if why:
                refused = refused or f"{urlsplit(got['final']).netloc}: {why}"
                continue
            if (got["status"] or 200) >= 400:
                continue
            seen.add(pagesrc.canonical(got["final"]))
            got["jobs"] = pagesrc._jobs_in(got, cfg)
            pages.append(got)
            rendered_pages.append(got)
            hit = await board_in(got)
            if hit:
                return found(hit)
            if len(got["jobs"]) >= 3:
                break
        if max((len(p["jobs"]) for p in pages), default=0) < 3:
            links = [u for r in rendered_pages for u in _listing_links(r["anchors"], r["final"])]
            for url in [u for u in dict.fromkeys(links) if pagesrc.canonical(u) not in seen][:3]:
                seen.add(pagesrc.canonical(url))
                try:
                    got = await pagesrc.read(client, url, cfg)
                except pagesrc.Blocked as e:
                    refused = refused or f"{urlsplit(url).netloc}: {e}"
                    continue
                except Exception:
                    continue
                pages.append(got)
                hit = await board_in(got)
                if hit:
                    return found(hit)

    # 3. Classic iCIMS portals have a search page that lists jobs once its frame has loaded.
    if max((len(p["jobs"]) for p in pages), default=0) < 3:
        hosts = list(dict.fromkeys(h.lower() for p in pages for h in _ICIMS_HOST.findall(_evidence(p))
                                   if not re.match(r"(cdn|images|api|login|c-\d)", h, re.I)))
        hosts.sort(key=lambda h: (not same_company(company, h), "hub" not in h, len(h)))
        for host in hosts[:2]:
            try:
                got = await pagesrc.read(client, f"https://{host}/jobs/search?ss=1", cfg, render=True)
            except Exception:
                continue
            if len(got["jobs"]) >= 2:
                got["board_url"] = f"https://{host}/jobs/search?ss=1&searchKeyword={{q}}"
                got["rendered"] = True
                pages.append(got)
                break

    # A board that is there but not answering (Workday takes its data centres down for maintenance) is
    # not "no board": say so and try again later, rather than settle for a worse way of reading it.
    if down:
        out.update(kind="error", detail=f"its {down} board is not answering right now; Headstart will try again later today")
        return out

    # 4. No board: is there a page whose links are the jobs?
    readable = [p for p in pages if p["jobs"]]
    if readable:
        best = max(readable, key=lambda p: (len(p["jobs"]), not p["rendered"]))
        url = best.get("board_url") or best["final"]
        icims = re.match(r"https://([a-z0-9-]+\.icims\.com)/jobs/search", url, re.I)
        if icims:                       # the portal's own search address, without the session tags it adds
            url = f"https://{icims.group(1).lower()}/jobs/search?ss=1&searchKeyword={{q}}"
        wanted = [j["title"] for j in best["jobs"] if pagesrc._wanted(j["title"], cfg)]
        titles = wanted[:3] + [j["title"] for j in best["jobs"] if j["title"] not in wanted][:max(0, 4 - len(wanted))]
        out.update(kind="page", source="page", board=pagesrc.make_board(url, best["rendered"]),
                   jobs=len(best["jobs"]), sample=" · ".join(titles)[:300], evidence=best["final"],
                   same=same_company(company, best["final"]),
                   detail=f"{len(best['jobs'])} job link{'s' if len(best['jobs']) != 1 else ''} on the page"
                          + (f", {len(wanted)} matching your titles right now" if wanted else ""))
        return out

    if refused:
        out.update(kind="blocked", detail=refused, evidence=refused.split(":")[0])
    elif not pages:
        out.update(kind="nothing", detail=out["detail"] or "the careers page did not load; it may have moved")
    else:
        system = f" (it uses {out['other']}, which Headstart cannot read)" if out["other"] else ""
        out.update(kind="nothing", evidence=pages[0]["final"],
                   detail=out["detail"] or f"the page loads but lists no jobs as links{system}")
    return out


async def _board_down(client: httpx.AsyncClient, text: str) -> str:
    """"Workday" when the text points at a Workday site that answers with a server error, else ""."""
    m = resolver._WORKDAY.search(text)
    if not m:
        return ""
    try:
        r = await client.get(f"https://{m.group(1).lower()}.{m.group(2).lower()}.myworkdayjobs.com/{m.group(3)}", timeout=12)
    except httpx.HTTPError:
        return "Workday"
    # Later in an outage Workday redirects to its static maintenance page (a 200), not a 5xx.
    return "Workday" if r.status_code >= 500 or "maintenance" in r.url.path.lower() else ""


async def investigate_many(companies: list[dict], cfg: Config, progress=None) -> list[dict]:
    sem = asyncio.Semaphore(4)
    done = 0

    async def one(client, c):
        nonlocal done
        async with sem:
            try:
                r = await asyncio.wait_for(investigate(c, cfg, client), timeout=240)
            except Exception as e:
                log.warning("could not investigate %s: %s", c.get("name"), e)
                r = {"company": c["name"], "kind": "error", "source": None, "board": None, "jobs": 0, "sample": "",
                     "evidence": "", "detail": f"the check itself failed ({type(e).__name__})", "same": False, "other": None}
            done += 1
            if progress:
                progress(done, len(companies))
            return r

    async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": cfg["scan"]["user_agent"]},
                                 limits=httpx.Limits(max_connections=12)) as client:
        return list(await asyncio.gather(*(one(client, c) for c in companies)))


# ---- from findings to changes -----------------------------------------------------------

def plan(cfg: Config, findings: list[dict]) -> dict:
    """Decide what each finding means for companies.yaml. Writes nothing.

    → {"changes": [{"company", "source", "board", "auto", "why", ...}], "held": reason or ""}
    A change is "auto" only when the board is tied to the same company; the rest wait for a tap."""
    companies = load_companies(cfg)
    taken = {(c["source"], c["board"]): c["name"] for c in companies if c.get("source") and c.get("board")}
    changes = []
    # Same-company findings claim their board first, so "Highspot → seismic.com" yields to Seismic itself.
    for f in sorted(findings, key=lambda f: not f.get("same")):
        if f["kind"] not in AUTOMATIC:
            continue
        key = (f["source"], f["board"])
        owner = taken.get(key)
        if owner and owner != f["company"]:
            f.update(kind="covered", detail=f"its careers page is now {owner}'s, which Headstart already reads",
                     covered_by=owner)
            continue
        taken[key] = f["company"]
        why = ""
        if f["source"] not in SOURCE_NAMES:
            why = f"unknown board type {f['source']}"
        elif not f.get("same"):
            where = urlsplit(f["evidence"]).netloc or f["evidence"]
            why = f"found on {where}, which is not {f['company']}'s own site"
        elif f["kind"] == "page" and f["jobs"] < 2:
            why = "one link is too little to be sure Headstart is reading the page right"
        changes.append({"company": f["company"], "source": f["source"], "board": f["board"], "auto": not why,
                        "why": why, "jobs": f["jobs"], "detail": f["detail"]})
    auto = [c for c in changes if c["auto"]]
    limit = int(cfg["careers"].get("max_auto_changes", 6))
    held = f"{len(auto)} companies would change in one run; the limit is {limit}" if len(auto) > limit else ""
    return {"changes": changes, "held": held}


def plan_text(p: dict) -> list[str]:
    lines = []
    for c in p["changes"]:
        how = "would attach" if c["auto"] else "NEEDS YOUR OK"
        lines.append(f"{c['company']}: {how} {c['source']} {c['board']} ({c['detail']})"
                     + (f" [{c['why']}]" if c["why"] else ""))
    auto = sum(1 for c in p["changes"] if c["auto"])
    lines.append(f"{auto} automatic change(s), {len(p['changes']) - auto} waiting for a tap")
    if p["held"]:
        lines.append("HELD, nothing would be written: " + p["held"])
    return lines


def attach(cfg: Config, company: str, source: str, board: str, dry_run: bool = False) -> str:
    """Point one company at a board (or at its careers page). The single place that writes this."""
    if source not in SOURCE_NAMES or not str(board or "").strip():
        raise ConfigGuard(f"{source!r} is not a board type Headstart can read")
    if source == "page" and not pagesrc.split_board(board)[0].startswith(("http://", "https://")):
        raise ConfigGuard("a careers page must be a full web address")
    companies = load_companies(cfg)
    hits = [c for c in companies if _key(c.get("name", "")) == _key(company)]
    if len(hits) != 1:
        raise ConfigGuard(f"{len(hits)} watched companies are named {company}; expected exactly one")
    other = next((c["name"] for c in companies if c is not hits[0] and c.get("source") == source
                  and c.get("board") == board), None)
    if other:
        raise ConfigGuard(f"{other} is already watched on that board")
    what = "its careers page" if source == "page" else f"its {SOURCE_TEXT.get(source, source)} board"
    if dry_run:
        return f"Dry run, nothing written. Would have: {company} read from {what} ({board})."
    hits[0].update(source=source, board=board)
    hits[0].pop("watch_manually", None)
    save_companies(cfg, companies)
    db.x("UPDATE career_checks SET applied_at=?, held=0 WHERE company=?", (now_iso(), hits[0]["name"]))
    return f"{company} is now read from {what}."


def detach(cfg: Config, company: str) -> str:
    """Stop reading a careers page automatically and put the company back on the look-yourself list."""
    companies = load_companies(cfg)
    hits = [c for c in companies if _key(c.get("name", "")) == _key(company) and c.get("source") == "page"]
    if len(hits) != 1:
        raise ConfigGuard(f"{company} is not read from a careers page")
    url = pagesrc.split_board(hits[0]["board"])[0]
    if "{q}" not in url:
        hits[0].setdefault("careers_url", url)
    hits[0].pop("source", None)
    hits[0].pop("board", None)
    hits[0]["watch_manually"] = True
    save_companies(cfg, companies)
    db.x("UPDATE career_checks SET kind='nothing', detail='you turned automatic reading off', held=0, "
         "applied_at=NULL WHERE company=?", (hits[0]["name"],))
    return f"{company} is back on your list to check yourself."


def record(findings: list[dict], changes: list[dict] | None = None) -> None:
    held = {c["company"] for c in (changes or []) if not c["auto"]}
    why = {c["company"]: c["why"] for c in (changes or [])}
    for f in findings:
        row = {"kind": f["kind"], "source": f.get("source"), "board": f.get("board"), "jobs": f.get("jobs") or 0,
               "sample": f.get("sample") or "", "evidence": f.get("evidence") or "", "detail": f.get("detail") or "",
               "held": int(f["company"] in held), "why_held": why.get(f["company"]) or "",
               "covered_by": f.get("covered_by") or "", "checked_at": now_iso()}
        if db.q1("SELECT company FROM career_checks WHERE company=?", (f["company"],)):
            sets = ", ".join(f"{k}=?" for k in row)
            db.x(f"UPDATE career_checks SET {sets} WHERE company=?", (*row.values(), f["company"]))
        else:
            db.insert("career_checks", {"company": f["company"], **row})


def apply(cfg: Config, p: dict, dry_run: bool = False, force: bool = False) -> list[str]:
    """Write the automatic changes of a plan. A held plan writes nothing unless force."""
    if p["held"] and not force:
        return []
    out = []
    for c in p["changes"]:
        if not c["auto"]:
            continue
        try:
            out.append(attach(cfg, c["company"], c["source"], c["board"], dry_run=dry_run))
        except ConfigGuard as e:
            log.warning("careers: %s not attached: %s", c["company"], e)
    return out


def retry_unfinished(cfg: Config) -> dict | None:
    """Look again at the companies whose last check found nothing or did not finish. A board that was
    down, or a list that failed to load that once, should not wait a week for the full recheck; a site
    that refuses automated visitors is not asked again until then."""
    names = [r["company"] for r in db.q("SELECT company FROM career_checks WHERE kind IN ('error', 'nothing') "
                                        "AND detail NOT LIKE 'you %'")]
    names = [n for n in names if _key(n) in {_key(c["name"]) for c in unreadable(cfg)}]
    return run(cfg, only=names) if names else None


def run(cfg: Config, only: list[str] | None = None, dry_run: bool = False, force: bool = False,
        progress=None) -> dict:
    """Investigate the companies with no readable board (or just `only`), record what was found, and
    attach what is safe to. → {"findings", "plan", "applied", "held"}"""
    todo = [c for c in unreadable(cfg) if not only or _key(c["name"]) in {_key(n) for n in only}]
    findings = asyncio.run(investigate_many(todo, cfg, progress)) if todo else []
    p = plan(cfg, findings)
    for line in plan_text(p):
        log.info("careers%s: %s", " (dry run)" if dry_run else "", line)
    if dry_run:
        return {"findings": findings, "plan": p, "applied": [], "held": p["held"]}
    record(findings, p["changes"])
    if not only:
        db.kv_set("periodic:careers", now_iso())      # a full check by hand counts as the scheduled one
    if p["held"] and not force:
        db.kv_set("careers_held", {"at": now_iso(), "why": p["held"], "changes": [c for c in p["changes"] if c["auto"]]})
        from . import notify
        notify.system_alert(cfg, f"Careers pages: {p['held']}. Nothing changed; open Careers pages to approve them.",
                            key="careers_held", cooldown_hours=24)
        for c in p["changes"]:
            db.x("UPDATE career_checks SET held=1, why_held=? WHERE company=? AND held=0",
                 (p["held"], c["company"]))
        return {"findings": findings, "plan": p, "applied": [], "held": p["held"]}
    applied = apply(cfg, p, force=force)
    if not only:
        db.kv_del("careers_held")
    return {"findings": findings, "plan": p, "applied": applied, "held": ""}


# ---- what the page shows ----------------------------------------------------------------

def looked(company: str) -> None:
    if db.q1("SELECT company FROM career_checks WHERE company=?", (company,)):
        db.x("UPDATE career_checks SET looked_at=? WHERE company=?", (now_iso(), company))
    else:
        db.insert("career_checks", {"company": company, "kind": "nothing", "looked_at": now_iso()})


def _due(row: dict | None, cfg: Config) -> bool:
    days = float(cfg["careers"].get("look_every_days", 3))
    mins = age_minutes((row or {}).get("looked_at"))
    return mins is None or mins >= days * 1440


def search_link(company: str, cfg: Config) -> str:
    """A web search the person can open in their own browser for the roles they want at this company."""
    from urllib.parse import quote_plus
    titles = " OR ".join(f'"{t}"' for t in config_search_terms(cfg)[:3])
    return "https://www.google.com/search?q=" + quote_plus(f'"{company}" ({titles}) jobs')


def overview(cfg: Config) -> dict:
    """Everything the Careers pages page needs: who needs a look, who needs an OK, who is read automatically."""
    companies = load_companies(cfg)
    checks = {r["company"]: r for r in db.q("SELECT * FROM career_checks")}
    boards = {b["key"]: b for b in db.q("SELECT * FROM boards WHERE active=1")}
    matched = {r["k"]: r["n"] for r in db.q(
        "SELECT source||':'||board k, COUNT(*) n FROM jobs WHERE status NOT IN ('filtered') GROUP BY k")}
    yours, oks, covered, auto = [], [], [], []
    rank = {"hot": 0, "normal": 1, "slow": 2}
    for c in companies:
        ck = checks.get(c["name"]) or {}
        if c.get("source") and c.get("board"):
            if c["source"] == "page" or ck.get("applied_at"):
                key = f"{c['source']}:{c['board']}"
                auto.append({**c, "check": ck, "b": boards.get(key) or {}, "matched": matched.get(key, 0),
                             "how": SOURCE_TEXT.get(c["source"], c["source"]),
                             "url": pagesrc.split_board(c["board"])[0].replace("{q}", "") if c["source"] == "page"
                             else c.get("careers_url")})
            continue
        item = {**c, "check": ck, "due": _due(ck, cfg), "search": search_link(c["name"], cfg),
                "open": c.get("careers_url") or (f"https://{c['domain']}" if c.get("domain") else "")}
        if ck.get("held") and ck.get("source") and ck.get("board"):
            oks.append(item)
        elif ck.get("kind") == "covered":
            covered.append(item)
        else:
            yours.append(item)
    yours.sort(key=lambda i: (not i["due"], rank.get(i.get("tier") or "normal", 1), i["check"].get("looked_at") or "", i["name"].lower()))
    auto.sort(key=lambda i: (not (i["b"].get("failures") or 0), i["source"] != "page", i["name"].lower()))
    return {"yours": yours, "oks": oks, "covered": covered, "auto": auto,
            "due": sum(1 for i in yours if i["due"]), "never": not checks,
            "held": db.kv_get("careers_held"), "last_run": db.kv_get("periodic:careers")}


def due_count(cfg: Config) -> int:
    """Companies waiting on the person: a look that is due, or a found board that needs their OK."""
    checks = {r["company"]: r for r in db.q("SELECT * FROM career_checks")}
    n = 0
    for c in unreadable(cfg):
        ck = checks.get(c["name"])
        if ck and ck.get("kind") == "covered":
            continue
        n += 1 if (ck and ck.get("held")) or _due(ck, cfg) else 0
    return n
