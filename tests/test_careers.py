"""Careers pages: companies with no readable job board. The page reader, the investigator, the rules
for attaching what it finds, and the dashboard page. No network: every site is a canned transport."""
import asyncio
import json

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from headstart import careers, db, pipeline
from headstart.config import ConfigGuard, load_companies
from headstart.scanner import _every
from headstart.sources import jibe, page, resolver, ukg
from headstart.web.app import make_app

LISTING = """<html><head><title>Careers</title></head><body>
<nav><a href="/products/solutions">Solutions</a><a href="/blog/what-a-solutions-engineer-does">What a Solutions Engineer does</a>
<a href="/careers/life-at-acme-2026">Life at Acme</a></nav>
<a href="/careers/senior-solutions-engineer/B9.371/"><div><h3>Senior Solutions Engineer</h3><span>Sales</span><span>Remote, US</span></div></a>
<a href="/careers/account-manager-education/58.37D/"><h3>Account Manager, Education</h3><p>CSM</p><p>London, GB</p></a>
<a href="/careers/0b0b653c-2d75-4bbb-aea1-1a805620b740?utm_source=x"><p>ENGINEERING</p><p>Site Reliability Engineer</p><p>Location:</p><p>Learn more</p></a>
<a href="/careers/senior-solutions-engineer/B9.371/#apply">Apply now</a>
</body></html>"""


def _companies(cfg, entries):
    cfg.path("companies").write_text(yaml.safe_dump({"companies": entries}, sort_keys=False))


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


@pytest.fixture()
def no_browser(monkeypatch):
    """Fail loudly if anything reaches for Chromium, and count the attempts."""
    calls = []

    async def nope(url, cfg, settle_ms=0):
        calls.append(url)
        raise page.NeedsBrowser("no browser in tests")
    monkeypatch.setattr(page, "load_rendered", nope)
    return calls


# ---- the page reader -------------------------------------------------------------------

def test_job_links_are_picked_out_of_a_careers_page_and_menus_are_not(cfg):
    jobs = page.extract(page.anchors_from_html(LISTING), "https://acme.example/careers", cfg)
    by = {j["title"]: j for j in jobs}
    assert set(by) == {"Senior Solutions Engineer", "Account Manager, Education", "Site Reliability Engineer"}
    assert by["Senior Solutions Engineer"]["location"] == "Remote, US"
    assert by["Account Manager, Education"]["location"] == "London, GB"
    # a department label is never passed off as the title or as the place
    assert by["Site Reliability Engineer"]["location"] is None
    assert by["Site Reliability Engineer"]["native_id"] == "https://acme.example/careers/0b0b653c-2d75-4bbb-aea1-1a805620b740"


@pytest.mark.parametrize("url,ok", [
    ("https://jobs.dayforcehcm.com/en-US/crestron/candidateportal/jobs/4825", True),
    ("https://acme.wd1.myworkdayjobs.com/Careers/job/Office---Denver/Solutions-Engineer_R12", True),
    ("https://careers.kula.ai/vidyard/34567-enterprise-account-manager", True),
    ("https://www.seismic.com/careers/job-detail/?jid=2388&pid=206", True),
    ("https://careers-shure.icims.com/jobs/5093/senior-solutions-engineer/job", True),
    ("https://acme.example/careers", False),
    ("https://acme.example/careers/benefits", False),
    ("https://acme.example/blog/hiring-2026-update", False),
    ("https://acme.example/jobs/search?q=engineer", False),
])
def test_what_counts_as_a_job_address(url, ok):
    assert page.looks_like_job_link(url) is ok


def test_a_refusal_is_recognised_and_an_ordinary_page_is_not():
    assert page.refusal(403, "<html>Forbidden</html>")
    assert page.refusal(200, "<html><title>Just a moment...</title><script src='https://challenges.cloudflare.com/x'></script></html>")
    assert page.refusal(200, "<html><title>Request Rejected</title></html>")
    assert not page.refusal(200, LISTING)
    assert not page.refusal(200, "<html>" + "x" * 30000 + "access denied to interns</html>")
    assert not page.refusal(404, "<html>Not found</html>")


def test_reading_a_page_board_and_its_search_words(cfg, no_browser):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, html=LISTING)

    async def go(board):
        async with _client(handler) as c:
            return await page.fetch_list(c, board, "Acme", cfg)
    ps = asyncio.run(go("https://acme.example/careers"))
    assert {p.title for p in ps} >= {"Senior Solutions Engineer"} and all(p.source == "page" for p in ps)
    se = next(p for p in ps if p.title == "Senior Solutions Engineer")
    assert se.uid.startswith("page:https://acme.example/careers:") and se.posted_at is None and not se.posted_precise
    seen.clear()
    asyncio.run(go("https://acme.example/jobs?keywords={q}"))
    assert len(seen) == len(cfg["scan"]["workday_search_terms"]) and "keywords=solutions+engineer" in seen[0]
    assert no_browser == []          # the plain page had the jobs, so Chromium was never needed


def test_a_site_that_refuses_is_left_alone_not_retried_in_a_browser(cfg, no_browser):
    async def go():
        async with _client(lambda req: httpx.Response(403, html="<html>Forbidden</html>")) as c:
            return await page.fetch_list(c, "https://acme.example/careers", "Acme", cfg)
    with pytest.raises(page.Blocked):
        asyncio.run(go())
    assert no_browser == []


def test_posting_detail_prefers_the_sites_own_structured_data(cfg, no_browser):
    ld = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Solutions Engineer",
          "description": "<p>Run discovery and demos.</p>" + "<p>More.</p>" * 40, "datePosted": "2026-11-10",
          "jobLocationType": "TELECOMMUTE",
          "jobLocation": {"@type": "Place", "address": {"addressLocality": "Denver", "addressRegion": "CO", "addressCountry": "US"}},
          "baseSalary": {"currency": "USD", "value": {"minValue": 120000, "maxValue": 150000, "unitText": "YEAR"}}}
    html = f'<html><body><script type="application/ld+json">{json.dumps(ld)}</script></body></html>'

    async def go(body):
        async with _client(lambda req: httpx.Response(200, html=body)) as c:
            return await page.fetch_detail(c, "https://acme.example/careers", "https://acme.example/careers/se-1", cfg)
    d = asyncio.run(go(html))
    assert d["description"].startswith("Run discovery") and d["location"] == "Remote; Denver, CO, US"
    assert page._ld_location({"jobLocationType": "TELECOMMUTE"}) is None      # "Remote" alone would overwrite "Remote, US"
    assert page._ld_location({"jobLocation": {"address": {"addressLocality": "Dubai", "addressRegion": "UNAVAILABLE",
                                                          "addressCountry": "AE"}}}) == "Dubai, AE"
    assert d["comp_max"] == 150000 and d["posted_at"].startswith("2026-11-10") and d["workplace"] == "remote"
    plain = "<html><body><nav>Menu Products Pricing</nav><main>" + "<p>We need a solutions engineer who can demo.</p>" * 30 + "</main></body></html>"
    d = asyncio.run(go(plain))
    assert "solutions engineer" in d["description"] and "Pricing" not in d["description"]


def test_a_role_found_on_a_page_goes_through_the_normal_rules(cfg):
    from headstart.sources import Posting
    board = "https://acme.example/careers"
    p = Posting(source="page", board=board, native_id="https://acme.example/careers/se-1", company="Acme",
                title="Solutions Engineer", location=None, url="https://acme.example/careers/se-1", posted_precise=False)
    info = pipeline.ingest(p, cfg, baseline=False, last_ok_at=None)
    job = db.job(info["job_id"])
    # no location on the link: nothing is pushed until the posting itself has been read
    assert info["push"] is False and job["stage"] == "triage" and job["loc_verdict"] == "maybe"
    other = Posting(source="page", board=board, native_id="https://acme.example/careers/am-2", company="Acme",
                    title="Account Manager", url="https://acme.example/careers/am-2")
    assert pipeline.ingest(other, cfg, baseline=False) is None


def test_a_careers_page_is_never_loaded_as_often_as_an_api_board(cfg):
    assert _every({"source": "greenhouse", "tier": "hot"}, cfg) == 3
    assert _every({"source": "page", "tier": "hot"}, cfg) == cfg["scan"]["page_min_minutes"] == 20
    assert _every({"source": "page", "tier": "slow"}, cfg) == 30


# ---- the two new board readers -----------------------------------------------------------

def test_icims_career_site_reader(cfg):
    data = {"totalCount": 1, "jobs": [{"data": {"slug": "7900", "title": "Senior Solutions Consultant",
            "location_name": "United States - Remote", "country": "United States", "description": "<p>About the role</p>",
            "posted_date": "2026-11-11T09:55:00+0000", "apply_url": "https://x.icims.com/jobs/7900/login",
            "categories": [{"name": "Sales"}]}}]}

    async def go():
        async with _client(lambda req: httpx.Response(200, json=data)) as c:
            return await jibe.fetch_list(c, "careers.acme.example", "Acme", cfg), \
                await resolver.check_jibe(c, "careers.acme.example")
    ps, hit = asyncio.run(go())
    assert len(ps) == 1 and ps[0].uid == "jibe:careers.acme.example:7900" and ps[0].workplace == "remote"
    assert ps[0].description == "About the role" and ps[0].posted_at.startswith("2026-11-11")
    assert ps[0].url == "https://careers.acme.example/jobs/7900" and hit == {"source": "jibe", "board": "careers.acme.example", "count": 1}


def test_ukg_reader_and_detail(cfg):
    board = "recruiting.ultipro.com|ACM1000ACME|7fa075f6-bea5-4ca8-89d4-1daa62de4051"
    opp = {"Id": "915a773b-7019-4eb7-a155-165e4709a03e", "Title": "Solutions Engineer", "JobCategoryName": "Sales",
           "PostedDate": "2026-11-05T13:38:59.557Z",
           "Locations": [{"LocalizedName": "Remote U.S.", "Address": {"Country": {"Code": "USA", "Name": "United States"}}}]}

    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, json={"opportunities": [opp], "totalCount": 1})
        detail = dict(opp, Description="<p>Lead demos.</p>")
        return httpx.Response(200, html=f"<script>var o = new US.Opportunity.CandidateOpportunityDetail({json.dumps(detail)});</script>")

    async def go():
        async with _client(handler) as c:
            return await ukg.fetch_list(c, board, "Acme", cfg), await ukg.fetch_detail(c, board, opp["Id"], cfg)
    ps, d = asyncio.run(go())
    assert ps[0].title == "Solutions Engineer" and ps[0].location == "Remote U.S." and ps[0].country == "United States"
    assert "OpportunityDetail?opportunityId=915a773b" in ps[0].url and d["description"] == "Lead demos."
    assert resolver.parse_job_url(ps[0].url) == {"source": "ukg", "board": board, "native_id": opp["Id"]}


# ---- investigating a company ---------------------------------------------------------------

def _investigate(cfg, company, handler):
    async def go():
        async with _client(handler) as c:
            return await careers.investigate(company, cfg, c)
    return asyncio.run(go())


def test_a_board_linked_from_the_careers_page_is_found_even_with_a_hyphen_in_its_name(cfg, no_browser):
    def handler(req):
        u = str(req.url)
        if u.startswith("https://boards-api.greenhouse.io/v1/boards/acmelearning-nam/jobs"):
            return httpx.Response(200, json={"jobs": [{"id": 1}, {"id": 2}]})
        if u.startswith("https://boards-api.greenhouse.io/v1/boards/acmelearning-nam"):
            return httpx.Response(200, json={"name": "Acme Health"})
        if u == "https://www.acme.example/careers":
            return httpx.Response(200, html='<a href="https://job-boards.greenhouse.io/acmelearning-nam">Open roles</a>')
        return httpx.Response(404)
    f = _investigate(cfg, {"name": "Acme Health", "domain": "acme.example", "careers_url": "https://www.acme.example/careers"}, handler)
    assert (f["kind"], f["source"], f["board"], f["same"]) == ("board", "greenhouse", "acmelearning-nam", True)


def test_the_open_positions_link_is_followed(cfg, no_browser):
    def handler(req):
        u = str(req.url)
        if u == "https://acme.example/careers":
            return httpx.Response(200, html='<p>Join us</p><a href="/open-positions/">Join the crew</a>')
        if u == "https://acme.example/open-positions/":
            return httpx.Response(200, html=LISTING.replace("/careers/", "/open-positions/"))
        return httpx.Response(404)
    f = _investigate(cfg, {"name": "Acme", "domain": "acme.example", "careers_url": "https://acme.example/careers"}, handler)
    assert f["kind"] == "page" and f["board"] == "https://acme.example/open-positions/" and f["jobs"] == 3 and f["same"]
    assert "Senior Solutions Engineer" in f["sample"] and "1 matching your titles" in f["detail"]


def test_a_blocked_site_is_reported_as_blocked_and_no_browser_is_tried(cfg, no_browser):
    f = _investigate(cfg, {"name": "Acme", "careers_url": "https://acme.example/careers"},
                     lambda req: httpx.Response(403, html="<title>Just a moment...</title>"))
    assert f["kind"] == "blocked" and "acme.example" in f["detail"] and no_browser == []


def test_a_board_that_is_down_is_not_mistaken_for_no_board(cfg, no_browser):
    """Workday answering 5xx (maintenance) must not downgrade the company to page reading or to nothing."""
    def handler(req):
        u = str(req.url)
        if "myworkdayjobs.com" in u:
            return httpx.Response(521, html="down")
        if u == "https://acme.example/careers":
            jobs = "".join(f'<a href="https://acme.wd1.myworkdayjobs.com/Careers/job/Denver/Sales-Engineer_R{i}">Sales Engineer {i}</a>' for i in range(4))
            return httpx.Response(200, html=jobs)
        return httpx.Response(404)
    company = {"name": "Acme", "domain": "acme.example", "careers_url": "https://acme.example/careers"}
    f = _investigate(cfg, company, handler)
    assert f["kind"] == "error" and "Workday board is not answering" in f["detail"] and f["board"] is None
    _companies(cfg, [dict(company, tier="hot", watch_manually=True)])
    assert careers.plan(cfg, [f])["changes"] == []
    careers.record([f])
    assert careers.due_count(cfg) == 1          # until it answers, it stays on the owner's list


def test_a_careers_page_on_another_companys_site_is_not_treated_as_the_same_company(cfg):
    c = {"name": "Highspot", "domain": "highspot.com"}
    assert careers.same_company(c, "https://www.highspot.com/careers/")
    assert careers.same_company(c, "https://careers-highspot.icims.com/jobs")
    assert not careers.same_company(c, "https://www.seismic.com/careers/job-listings/")
    assert careers.same_company({"name": "Clearwater Analytics", "domain": "clearwateranalytics.com"},
                                "https://cwan.com/company/careers/", "clearwateranalytics.wd1.myworkdayjobs.com|clearwateranalytics|Careers")


# ---- from findings to companies.yaml ---------------------------------------------------------

def _finding(name, kind="board", source="greenhouse", board=None, same=True, jobs=12, evidence=None):
    return {"company": name, "kind": kind, "source": source, "board": board or name.lower(), "jobs": jobs, "sample": "",
            "evidence": evidence or f"https://{name.lower()}.example/careers", "detail": f"{jobs} jobs", "same": same, "other": None}


def test_only_same_company_findings_are_automatic_and_a_shared_page_is_covered(cfg):
    _companies(cfg, [{"name": n, "tier": "normal", "watch_manually": True} for n in ("Acme", "Beta", "Gamma", "Delta")])
    seismic = "https://www.gamma.example/careers/job-listings/"
    p = careers.plan(cfg, [
        _finding("Acme"),
        _finding("Beta", same=False, evidence="https://www.parent.example/careers"),
        _finding("Delta", kind="page", source="page", board=seismic, same=False, evidence=seismic),   # listed first on purpose
        _finding("Gamma", kind="page", source="page", board=seismic, evidence=seismic),
    ])
    by = {c["company"]: c for c in p["changes"]}
    assert by["Acme"]["auto"] and by["Gamma"]["auto"] and not by["Beta"]["auto"]
    assert "www.parent.example, which is not Beta's own site" in by["Beta"]["why"]
    assert "Delta" not in by and not p["held"]


def test_a_run_that_changes_too_many_companies_is_held_whole(cfg, monkeypatch):
    names = [f"Co{i}" for i in range(8)]
    _companies(cfg, [{"name": n, "tier": "normal", "watch_manually": True} for n in names])
    findings = [_finding(n) for n in names]

    async def fake(companies, cfg, progress=None):
        return [dict(f) for f in findings]
    monkeypatch.setattr(careers, "investigate_many", fake)
    res = careers.run(cfg, dry_run=True)
    assert res["held"] and db.q("SELECT * FROM career_checks") == []          # a dry run records nothing
    res = careers.run(cfg)
    assert "8 companies would change in one run; the limit is 6" in res["held"] and res["applied"] == []
    assert not any(c.get("source") for c in load_companies(cfg))                   # nothing written
    assert len(db.kv_get("careers_held")["changes"]) == 8
    assert db.scalar("SELECT COUNT(*) FROM career_checks WHERE held=1") == 8      # each waits on the page
    res = careers.run(cfg, force=True)
    assert len(res["applied"]) == 8 and all(c.get("source") == "greenhouse" and "watch_manually" not in c
                                            for c in load_companies(cfg))
    assert db.kv_get("careers_held") is None and db.kv_get("periodic:careers")


def test_attach_refuses_what_it_cannot_stand_behind(cfg):
    _companies(cfg, [{"name": "Acme", "tier": "normal", "watch_manually": True},
                     {"name": "Beta", "tier": "normal", "source": "greenhouse", "board": "beta"}])
    with pytest.raises(ConfigGuard):
        careers.attach(cfg, "Acme", "linkedin", "acme")
    with pytest.raises(ConfigGuard):
        careers.attach(cfg, "Acme", "page", "acme.example/careers")           # not a full address
    with pytest.raises(ConfigGuard):
        careers.attach(cfg, "Acme", "greenhouse", "beta")                     # Beta's board
    with pytest.raises(ConfigGuard):
        careers.attach(cfg, "Nobody", "greenhouse", "nobody")
    assert "Dry run" in careers.attach(cfg, "Acme", "page", "https://acme.example/careers", dry_run=True)
    assert "source" not in load_companies(cfg)[0]
    careers.attach(cfg, "Acme", "page", "js|https://acme.example/careers")
    acme = load_companies(cfg)[0]
    assert acme["source"] == "page" and acme["board"].startswith("js|") and "watch_manually" not in acme
    careers.detach(cfg, "Acme")
    acme = load_companies(cfg)[0]
    assert "source" not in acme and acme["watch_manually"] and acme["careers_url"] == "https://acme.example/careers"


# ---- the page ------------------------------------------------------------------------------

def test_careers_page_shows_the_three_lists_and_acts_on_them(cfg):
    _companies(cfg, [
        {"name": "Blocked Co", "tier": "hot", "careers_url": "https://blocked.example/careers", "watch_manually": True},
        {"name": "Moved Co", "tier": "normal", "domain": "moved.example", "watch_manually": True},
        {"name": "Twin Co", "tier": "normal", "watch_manually": True},
        {"name": "Page Co", "tier": "normal", "source": "page", "board": "https://page.example/careers"},
        {"name": "Api Co", "tier": "normal", "source": "greenhouse", "board": "apico"},
    ])
    careers.record([
        {"company": "Blocked Co", "kind": "blocked", "detail": "blocked.example: it shows a bot check"},
        {"company": "Moved Co", "kind": "page", "source": "page", "board": "https://parent.example/jobs", "jobs": 13,
         "detail": "13 job links on the page", "sample": "Solutions Engineer", "evidence": "https://parent.example/jobs"},
        {"company": "Twin Co", "kind": "covered", "detail": "its careers page is now Page Co's, which Headstart already reads",
         "covered_by": "Page Co"},
    ], [{"company": "Moved Co", "auto": False, "why": "found on parent.example, which is not Moved Co's own site"}])
    c = TestClient(make_app(cfg), follow_redirects=False)
    html = c.get("/careers").text
    assert "Its site turns automated visitors away" in html and "not looked at yet" in html
    assert "found on parent.example, which is not Moved Co" in html and "Remove Twin Co from the list" in html
    assert "Page Co" in html and "Api Co" not in html                 # an ordinary board is not this page's business
    assert careers.due_count(cfg) == 2
    assert "Careers pages" in c.get("/more").text and "Careers pages" in c.get("/today").text
    assert "Check yourself" not in c.get("/sources").text and 'href="/careers"' in c.get("/sources").text

    assert c.post("/careers/looked", data={"name": "Blocked Co"}).status_code == 303
    assert "you looked" in c.get("/careers").text and careers.due_count(cfg) == 1
    assert c.post("/careers/attach", data={"name": "Moved Co"}).status_code == 303
    moved = next(x for x in load_companies(cfg) if x["name"] == "Moved Co")
    assert moved["source"] == "page" and moved["board"] == "https://parent.example/jobs"
    assert c.post("/careers/attach", data={"name": "Blocked Co"}).status_code == 404     # nothing was found for it
    assert c.post("/careers/dismiss", data={"name": "Twin Co"}).status_code == 303
    assert "Remove Twin Co from the list" not in c.get("/careers").text
    assert c.post("/careers/manual", data={"name": "Page Co"}).status_code == 303
    assert "source" not in next(x for x in load_companies(cfg) if x["name"] == "Page Co")
    assert c.post("/careers/url", data={"name": "Blocked Co", "url": "not a link"}).status_code == 303
    assert next(x for x in load_companies(cfg) if x["name"] == "Blocked Co")["careers_url"] == "https://blocked.example/careers"
