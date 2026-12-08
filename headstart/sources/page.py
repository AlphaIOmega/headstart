"""Careers pages on no job board Headstart has an adapter for: read the page itself.

Board token: the address of the page that lists the jobs, e.g. "https://example.com/careers".
  - "{q}" in the address is filled with each of scan.page_search_terms in turn, for big sites that
    only show one page of results ("https://careers.example.com/jobs?keywords={q}").
  - A "js|" prefix means the list only appears once the page's scripts have run, so it is loaded in
    headless Chromium every time. Without it the plain page is read first and Chromium is the fallback.

A posting here is a link that looks like a job: its address has the shape of a job page and its text
reads like a job title. There is no posting date, so the first-seen time is what the clock runs on.

A page that refuses automated visitors (403, a CAPTCHA, a bot check) raises Blocked and is left alone:
Headstart does not disguise itself or retry in a browser to get past a refusal.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from ..config import search_terms
from ..util import clip, html_to_text, to_iso
from . import Listing, Posting, search_scope

log = logging.getLogger(__name__)


class Blocked(Exception):
    """The site refuses automated visitors."""


class NeedsBrowser(Exception):
    """Chromium (Playwright) is not installed, and this page cannot be read without it."""


_CHALLENGE = re.compile(
    r"just a moment\.\.\.|attention required!|request rejected|_incapsula_resource|hcaptcha\.com|"
    r"challenges\.cloudflare\.com|cf-challenge|captcha-delivery\.com|px-captcha|pardon our interruption|"
    r"the request could not be satisfied|access denied|are you a (human|robot)|verify you are (a )?human", re.I)
_REFUSED = (401, 403, 429)

_JUNK_LINE = re.compile(
    r"^(apply( now| today| here)?|learn more|read more|view (job|role|details|position|opening)s?|details|"
    r"see (job|details|more)|more info(rmation)?|new|hot|featured|location:?|locations:?|department:?|team:?|"
    r"posted\b.*|job id\b.*|req(uisition)?\.?\s*(id|#|number)?\b.*|full[- ]time|part[- ]time|regular|"
    r"[→›»>+]|\(opens in a new (tab|window)\))$", re.I)
_ROLE = re.compile(
    r"\b(engineer|manager|consultant|specialist|architect|analyst|director|developer|designer|"
    r"representative|executive|lead|associate|coordinator|administrator|intern|scientist|counsel|"
    r"accountant|recruiter|partner|officer|technician|writer|strategist|advisor|adviser|agent|president|"
    r"researcher|trainer|instructor|editor|producer|planner|buyer|controller|attorney|paralegal|assistant|"
    r"supervisor|operator|programmer|sdr|bdr|devops|sre|evangelist|expert|champion|principal|head of)s?\b", re.I)
_JOB_SEG = re.compile(
    r"^(jobs?|job-?details?|job-?search|job-?listings?|careers?|(open-)?positions?|(open-)?roles?|openings?|opportunit(y|ies)|opportunitydetail|"
    r"vacanc(y|ies)|requisitions?|postings?|roles?|jobdetail|jobboard|candidateportal|o|p|j)$", re.I)
_JOB_QUERY = {"gh_jid", "jobid", "job_id", "jid", "opportunityid", "pid", "reqid", "req_id", "requisitionid",
              "job", "jobcode", "lever-id", "ashby_jid", "p"}
_NOT_JOB_PATH = re.compile(
    r"/(blog|news|press|resources?|events?|webinars?|customers?|case-stud(y|ies)|products?|pricing|"
    r"legal|privacy|terms|support|help|docs?|login|signin|sign-in|register|search|saved-jobs|"
    r"talent-(community|network)|job-alerts?)(/|$)", re.I)
_TRACKING = re.compile(r"^(utm_\w+|gh_src|source|src|ref|referrer|lever-origin|lever-source|trk|sid|iis|iisn|mode)$", re.I)
_ID_TAIL = re.compile(r"\d|^[0-9a-f]{8}-[0-9a-f]{4}-|^[a-z0-9]+(-[a-z0-9]+){2,}$", re.I)
_PLACE = re.compile(
    r",|\b(remote|hybrid|on-?site|united states|usa|u\.s\.|anywhere|nationwide|north america|emea|apac|"
    r"canada|india|united kingdom|uk|germany|france|ireland|israel|australia|singapore|japan|brazil|mexico)\b", re.I)

_render_slots = threading.BoundedSemaphore(2)       # at most two headless pages at once, whoever asks


# ---- addresses ------------------------------------------------------------------------

def split_board(board: str) -> tuple[str, bool]:
    """→ (address, always_render)."""
    board = (board or "").strip()
    if board.startswith("js|"):
        return board[3:], True
    return board, False


def make_board(url: str, render: bool = False) -> str:
    return ("js|" if render else "") + url.strip()


def urls_for(board: str, cfg) -> list[str]:
    url, _ = split_board(board)
    if "{q}" not in url:
        return [url]
    terms = cfg["scan"].get("page_search_terms") or search_terms(cfg)
    return [url.replace("{q}", quote_plus(t)) for t in terms]


def canonical(url: str) -> str:
    """A job link without its tracking tags, so the same job is the same job on the next read."""
    s = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(s.query, keep_blank_values=True) if not _TRACKING.match(k)])
    path = s.path if s.path == "/" else s.path.rstrip("/")
    return urlunsplit((s.scheme.lower(), s.netloc.lower(), path, query, ""))


# ---- finding the jobs among a page's links ------------------------------------------------

def looks_like_job_link(url: str) -> bool:
    s = urlsplit(url)
    if s.scheme not in ("http", "https") or _NOT_JOB_PATH.search(s.path):
        return False
    if any(k.lower() in _JOB_QUERY and v for k, v in parse_qsl(s.query)):
        return True
    segs = [p for p in s.path.split("/") if p]
    for i, seg in enumerate(segs):
        if _JOB_SEG.match(seg) and any(_ID_TAIL.search(t) for t in segs[i + 1:]):
            return True
    # "/acme/34567-account-manager": a numbered slug is a posting on the smaller job systems.
    return bool(segs) and bool(re.match(r"^\d{3,}-[a-z0-9]+(-[a-z0-9]+)+$", segs[-1], re.I))


def looks_like_title(text: str) -> bool:
    words = text.split()
    return 1 <= len(words) <= 14 and 4 <= len(text) <= 120 and bool(_ROLE.search(text)) and not text.endswith("?")


def _lines(text: str) -> list[str]:
    out = []
    for raw in (text or "").replace("\r", "\n").split("\n"):
        line = re.sub(r"\s+", " ", raw).strip(" \t|·•-–—")
        if line and not _JUNK_LINE.match(line):
            out.append(line)
    return out


def _wanted(title: str, cfg) -> bool:
    from ..match import title_tier
    return title_tier(title, cfg)[0] in ("core", "adjacent")


def read_link(text: str, cfg) -> tuple[str, str | None]:
    """Split a link's text into (title, location). Cards often read "DEPARTMENT / Title / City, ST"."""
    lines = _lines(text)[:8]
    if not lines:
        return "", None
    title = next((ln for ln in lines if _wanted(ln, cfg)), None) \
        or next((ln for ln in lines if looks_like_title(ln)), None) or lines[0]
    rest = [ln for ln in lines if ln != title and len(ln) <= 70]
    # Only a line that reads like a place is kept; a department name passed off as a location
    # would send the role to the wrong pile, and a missing location just means "read the posting".
    place = next((ln for ln in rest if _PLACE.search(ln) and not looks_like_title(ln)), None)
    return clip(title, 160), place


def extract(anchors: list[tuple[str, str]], page_url: str, cfg) -> list[dict]:
    """Job-shaped links among (address, text) pairs → [{"url", "native_id", "title", "location"}].

    A link counts when its address has the shape of a job page and its text reads like a job title.
    A title that matches the search (Solutions Engineer…) counts on text alone, unless the address
    is plainly something else (a blog post, a product page)."""
    here = canonical(page_url)
    found: dict[str, dict] = {}
    for href, text in anchors:
        if not href or not text or not text.strip():
            continue
        url = urljoin(page_url, href.strip())
        s = urlsplit(url)
        if s.scheme not in ("http", "https"):
            continue
        key = canonical(url)
        if key == here:
            continue
        title, place = read_link(text, cfg)
        if not title:
            continue
        shaped = looks_like_job_link(url)
        wanted = _wanted(title, cfg) and len(title.split()) <= 14
        if not ((shaped and looks_like_title(title)) or (wanted and not _NOT_JOB_PATH.search(s.path))):
            continue
        prev = found.get(key)
        if prev and (prev["location"] or not place):
            continue
        found[key] = {"url": url.split("#")[0], "native_id": key, "title": title, "location": place}
    return list(found.values())


class _Anchors(HTMLParser):
    """(href, text) for every link in plain HTML, with line breaks where the page breaks lines."""
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "span", "td", "small", "strong"}

    def __init__(self):
        super().__init__()
        self.out: list[tuple[str, str]] = []
        self.href: str | None = None
        self.buf: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "svg"):
            self.skip += 1
        elif tag == "a":
            self._close()
            self.href = dict(attrs).get("href")
            self.buf = []
        elif self.href is not None and tag in self.BLOCK:
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "svg"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a":
            self._close()
        elif self.href is not None and tag in self.BLOCK:
            self.buf.append("\n")

    def handle_data(self, data):
        if self.href is not None and not self.skip:
            self.buf.append(data)

    def _close(self):
        if self.href:
            self.out.append((self.href, "".join(self.buf)))
        self.href, self.buf = None, []


def anchors_from_html(html: str) -> list[tuple[str, str]]:
    p = _Anchors()
    try:
        p.feed(html or "")
        p._close()
    except Exception:
        return []
    return p.out


# ---- structured data (schema.org JobPosting) ------------------------------------------------

def jsonld_jobs(html: str) -> list[dict]:
    out: list[dict] = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            kind = node.get("@type")
            if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                out.append(node)
            for v in node.values():
                if isinstance(v, (list, dict)):
                    walk(v)

    for m in re.finditer(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", html or "", re.S | re.I):
        try:
            walk(json.loads(m.group(1).strip()))
        except ValueError:
            continue
    return out


def _ld_location(j: dict) -> str | None:
    places = j.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    out = []
    for p in places[:6]:
        a = (p or {}).get("address") if isinstance(p, dict) else None
        if isinstance(a, str):
            out.append(a.strip())
        elif isinstance(a, dict):
            country = a.get("addressCountry")
            if isinstance(country, dict):
                country = country.get("name")
            parts = [a.get("addressLocality"), a.get("addressRegion"), country]
            text = ", ".join(str(x).strip() for x in parts
                             if x and str(x).strip() and str(x).strip().upper() not in ("UNAVAILABLE", "N/A", "NONE"))
            if text:
                out.append(text)
    # "Remote" alone says less than the listing usually did ("Remote, US"), so it is only a prefix to a place.
    if out and str(j.get("jobLocationType") or "").upper() == "TELECOMMUTE":
        out.insert(0, "Remote")
    return "; ".join(dict.fromkeys(out)) or None


def _ld_pay(j: dict) -> tuple[str | None, int | None, int | None]:
    b = j.get("baseSalary")
    if not isinstance(b, dict):
        return None, None, None
    v = b.get("value") if isinstance(b.get("value"), dict) else b
    try:
        lo, hi = int(float(v.get("minValue") or 0)), int(float(v.get("maxValue") or v.get("value") or 0))
    except (TypeError, ValueError):
        return None, None, None
    if not hi:
        return None, None, None
    cur, unit = b.get("currency") or v.get("currency") or "USD", str(v.get("unitText") or "YEAR").upper()
    text = f"{lo:,}–{hi:,} {cur}" + ("" if unit == "YEAR" else f" per {unit.lower()}")
    if cur != "USD" or unit != "YEAR" or hi < 1000:
        return text, None, None
    return text, lo or None, hi


def detail_from_jsonld(j: dict) -> dict:
    comp, lo, hi = _ld_pay(j)
    return {"description": html_to_text(j.get("description")) or None, "location": _ld_location(j),
            "workplace": "remote" if str(j.get("jobLocationType") or "").upper() == "TELECOMMUTE" else None,
            "posted_at": to_iso(j.get("datePosted")), "comp": comp, "comp_min": lo, "comp_max": hi}


# ---- loading pages --------------------------------------------------------------------

def refusal(status: int | None, html: str) -> str:
    """Why this answer counts as "no automated visitors", or ""."""
    head = (html or "")[:6000]
    if _CHALLENGE.search(head) and (status in (*_REFUSED, 503) or len(html or "") < 20000):
        return "it shows a bot check"
    if status in _REFUSED:
        return f"it answers {status} to automated visitors"
    return ""


async def load_static(client: httpx.AsyncClient, url: str, timeout: float = 20) -> dict:
    r = await client.get(url, timeout=timeout)
    return {"status": r.status_code, "final": str(r.url), "html": r.text[:3_000_000], "rendered": False}


_GRAB = """() => Array.from(document.querySelectorAll('a[href]')).slice(0, 4000).map(a => {
  let t = (a.innerText || a.textContent || '').trim();
  if (!t || /^(apply|view|learn more|read more|details|see |more )/i.test(t)) {
    const card = a.closest('li, tr, article, [class*="job" i], [class*="position" i], [class*="opening" i], [class*="card" i]');
    const ct = card ? (card.innerText || '').trim() : '';
    if (ct && ct.length < 400) t = ct;
    else if (a.getAttribute('aria-label')) t = a.getAttribute('aria-label');
  }
  return [a.href, t.slice(0, 500)];
})"""


async def load_rendered(url: str, cfg, settle_ms: int = 9000) -> dict:
    """Load the page in headless Chromium and return its links (every frame), the hosts it called
    and its text. One plain page load, identified as headless Chrome; nothing is clicked or typed."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        raise NeedsBrowser("Playwright is not installed") from e
    await asyncio.to_thread(_render_slots.acquire)
    try:
        async with async_playwright() as pw:
            kwargs = {"headless": True}
            if cfg["apply"].get("browser_channel"):
                kwargs["channel"] = cfg["apply"]["browser_channel"]
            try:
                browser = await pw.chromium.launch(**kwargs)
            except Exception as e:
                raise NeedsBrowser(f"Chromium would not start: {str(e)[:120]}") from e
            try:
                page = await browser.new_page()
                requests: list[str] = []
                page.on("request", lambda r: requests.append(r.url[:300]) if len(requests) < 600 else None)
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=35000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=settle_ms)
                except Exception:
                    pass
                anchors, frames = [], []
                for f in page.frames:
                    try:
                        anchors += [(a[0], a[1]) for a in await f.evaluate(_GRAB)]
                        if f is not page.main_frame and f.url.startswith("http"):
                            frames.append(f.url)
                    except Exception:
                        continue
                html = await page.content()
                try:
                    text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                except Exception:
                    text = ""
                return {"status": resp.status if resp else None, "final": page.url, "html": html[:3_000_000],
                        "anchors": anchors, "frames": frames, "requests": requests, "text": text, "rendered": True}
            finally:
                await browser.close()
    finally:
        _render_slots.release()


async def read(client: httpx.AsyncClient, url: str, cfg, render: bool | None = None) -> dict:
    """Read one listing page. render: True = Chromium, False = plain only, None = plain, then Chromium
    if the plain page shows no jobs. → {"jobs", "status", "final", "rendered", "html", ...}.
    Raises Blocked when the site refuses automated visitors."""
    got = None
    if render is not True:
        try:
            got = await load_static(client, url, timeout=cfg["scan"]["timeout_seconds"])
        except httpx.HTTPError as e:
            if render is False:
                raise
            log.debug("plain read of %s failed (%s); trying Chromium", url, type(e).__name__)
        if got:
            why = refusal(got["status"], got["html"])
            if why:
                raise Blocked(why)
            got["jobs"] = _jobs_in(got, cfg)
            if got["jobs"] or render is False:
                return got
    page = await load_rendered(url, cfg)
    why = refusal(page["status"], page["html"])
    if why:
        raise Blocked(why)
    page["jobs"] = _jobs_in(page, cfg)
    if got and not page["jobs"] and (page["status"] or 500) >= 400 > (got["status"] or 500):
        return got
    return page


def _jobs_in(got: dict, cfg) -> list[dict]:
    anchors = got.get("anchors") or anchors_from_html(got["html"])
    jobs = {j["native_id"]: j for j in extract(anchors, got["final"], cfg)}
    for ld in jsonld_jobs(got["html"])[:300]:
        url, title = ld.get("url"), str(ld.get("title") or "").strip()
        if isinstance(url, str) and url.startswith("http") and title and canonical(url) != canonical(got["final"]):
            key = canonical(url)
            jobs.setdefault(key, {"url": url, "native_id": key, "title": clip(title, 160), "location": None})
            jobs[key]["location"] = jobs[key]["location"] or _ld_location(ld)
    return list(jobs.values())


# ---- the adapter interface ----------------------------------------------------------------

async def fetch_list(client: httpx.AsyncClient, board: str, company: str, cfg) -> list[Posting]:
    _, always = split_board(board)
    seen: dict[str, Posting] = {}
    statuses = []
    for url in urls_for(board, cfg):
        got = await read(client, url, cfg, render=True if always else None)
        statuses.append(got["status"] or 0)
        for j in got["jobs"]:
            seen.setdefault(j["native_id"], Posting(
                source="page", board=board, native_id=j["native_id"], company=company, title=j["title"],
                location=j["location"], url=j["url"], apply_url=j["url"], posted_precise=False))
    if not seen and statuses and min(statuses) >= 400:
        raise httpx.HTTPError(f"the careers page answered {min(statuses)}")
    url0, _ = split_board(board)
    terms = (cfg["scan"].get("page_search_terms") or search_terms(cfg)) if "{q}" in url0 else []
    return Listing(seen.values(), complete=True, scope=search_scope(terms))


async def fetch_detail(client: httpx.AsyncClient, board: str, native_id: str, cfg) -> dict:
    """The posting's own page: structured data when the site publishes it, else the page text."""
    url = native_id
    if urlsplit(url).netloc.lower().endswith(".icims.com") and "in_iframe" not in url:
        url += ("&" if "?" in url else "?") + "in_iframe=1"       # iCIMS draws the posting inside a frame
    got = await load_static(client, url, timeout=cfg["scan"]["timeout_seconds"])
    if refusal(got["status"], got["html"]):
        return {}
    ld = jsonld_jobs(got["html"])
    if ld and ld[0].get("description"):
        return detail_from_jsonld(ld[0])
    text = _main_text(got["html"])
    if len(text) < 600:                     # the description is drawn by script
        try:
            page = await load_rendered(native_id, cfg, settle_ms=7000)
        except NeedsBrowser:
            page = None
        if page and not refusal(page["status"], page["html"]):
            ld = jsonld_jobs(page["html"])
            if ld and ld[0].get("description"):
                return detail_from_jsonld(ld[0])
            text = max(text, (page.get("text") or "").strip(), key=len)
    return {"description": clip(text, 20000)} if len(text) >= 200 else {}


def _main_text(html: str) -> str:
    """The page's text without its header, menus and footer, as far as plain tags tell."""
    body = re.sub(r"<(nav|header|footer|form|noscript)\b.*?</\1>", " ", html or "", flags=re.S | re.I)
    m = re.search(r"<(main|article)\b.*?</\1>", body, re.S | re.I)
    return html_to_text(m.group(0) if m and len(m.group(0)) > 800 else body)
