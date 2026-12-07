"""Adapter parsing against recorded response shapes (no network)."""
import asyncio
import json

import httpx

from headstart.config import make_config
from headstart.sources import ashby, greenhouse, lever, workday
from headstart.sources.resolver import parse_job_url, slugs

cfg = make_config()

GREENHOUSE = {"jobs": [{"id": 101, "title": "Solutions Engineer", "location": {"name": "United States"},
                        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/101",
                        "updated_at": "2026-11-05T01:00:03-05:00", "first_published": "2026-10-14T01:18:53-04:00",
                        "company_name": "Acme"}]}
GREENHOUSE_DETAIL = {
    "id": 101, "title": "Solutions Engineer", "location": {"name": "United States"},
    "content": "&lt;p&gt;Run &lt;strong&gt;demos&lt;/strong&gt;.&lt;/p&gt;&lt;ul&gt;&lt;li&gt;REST APIs&lt;/li&gt;&lt;/ul&gt;",
    "first_published": "2026-10-14T01:18:53-04:00",
    "pay_input_ranges": [{"min_cents": 12000000, "max_cents": 15000000, "currency_type": "USD", "title": "Base"}],
    "questions": [
        {"label": "First Name", "required": True, "fields": [{"name": "first_name", "type": "input_text", "values": []}]},
        {"label": "Resume/CV", "required": True, "fields": [{"name": "resume", "type": "input_file", "values": []},
                                                            {"name": "resume_text", "type": "textarea", "values": []}]},
        {"label": "Why us?", "required": True, "fields": [{"name": "question_9", "type": "textarea", "values": []}]},
        {"label": "Authorized?", "required": True, "fields": [{"name": "question_10", "type": "multi_value_single_select",
                                                               "values": [{"label": "Yes"}, {"label": "No"}]}]},
    ]}
LEVER = [{"id": "aaaaaaaa-0000-0000-0000-000000000001", "text": "Sales Engineer",
          "categories": {"location": "Remote - US", "allLocations": ["Remote - US", "Denver, CO"], "team": "Sales"},
          "workplaceType": "remote", "country": "US", "createdAt": 1794000000000,
          "hostedUrl": "https://jobs.lever.co/acme/aaaaaaaa-0000-0000-0000-000000000001",
          "applyUrl": "https://jobs.lever.co/acme/aaaaaaaa-0000-0000-0000-000000000001/apply",
          "descriptionPlain": "About the role.", "lists": [{"text": "You will", "content": "<li>demo</li>"}],
          "additionalPlain": "EEO statement.", "salaryRange": {"min": 105000, "max": 140000, "currency": "USD"}}]
ASHBY = {"apiVersion": "1", "jobs": [
    {"id": "bbbbbbbb-0000-0000-0000-000000000002", "title": "Solutions Consultant", "location": "US-REMOTE",
     "secondaryLocations": [{"location": "Denver, Colorado"}], "isListed": True, "isRemote": True, "workplaceType": "Remote",
     "address": {"postalAddress": {"addressCountry": "United States"}}, "publishedAt": "2026-11-10T14:44:49.699+00:00",
     "jobUrl": "https://jobs.ashbyhq.com/acme/bbbbbbbb-0000-0000-0000-000000000002",
     "applyUrl": "https://jobs.ashbyhq.com/acme/bbbbbbbb-0000-0000-0000-000000000002/application",
     "descriptionPlain": "Do things.", "compensation": {"scrapeableCompensationSalarySummary": "$165K - $185K"}},
    {"id": "hidden", "title": "Unlisted", "isListed": False}]}
WORKDAY = {"total": 1, "jobPostings": [{"title": "Solutions Engineer", "externalPath": "/job/Remote/SE_1",
                                        "locationsText": "2 Locations", "postedOn": "Posted Yesterday"}]}


def client_for(routes):
    def handler(request: httpx.Request) -> httpx.Response:
        for frag, body in routes.items():
            if frag in str(request.url):
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": "not found"})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


def test_greenhouse_list_and_detail():
    async def go():
        async with client_for({"/jobs/101": GREENHOUSE_DETAIL, "/boards/acme/jobs": GREENHOUSE}) as c:
            return await greenhouse.fetch_list(c, "acme", "Acme", cfg), await greenhouse.fetch_detail(c, "acme", "101", cfg)
    postings, detail = run(go())
    p = postings[0]
    assert (p.uid, p.title, p.location) == ("greenhouse:acme:101", "Solutions Engineer", "United States")
    assert p.posted_at.startswith("2026-10-14T05:18:53")          # first_published, never updated_at
    assert "demos" in detail["description"] and "<" not in detail["description"]
    assert (detail["comp_min"], detail["comp_max"]) == (120000, 150000)
    q = {x["id"]: x for x in detail["questions"]}
    assert q["question_10"]["options"] == ["Yes", "No"] and q["question_9"]["label"] == "Why us?"
    assert q["resume"]["alt_ids"] == ["resume_text"]


def test_lever():
    async def go():
        async with client_for({"/postings/acme": LEVER}) as c:
            return await lever.fetch_list(c, "acme", "Acme", cfg)
    p = run(go())[0]
    assert p.location == "Remote - US; Denver, CO" and p.remote is True and p.country == "US"
    assert p.apply_url.endswith("/apply") and (p.comp_min, p.comp_max) == (105000, 140000)
    assert "demo" in p.description and "EEO statement." in p.description


def test_lever_unknown_board_raises():
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"ok": False, "error": "Document not found"}))) as c:
            return await lever.fetch_list(c, "nope", "Nope", cfg)
    try:
        run(go())
        assert False, "should have raised"
    except ValueError:
        pass


def test_ashby_skips_unlisted_and_reads_pay():
    async def go():
        async with client_for({"/job-board/acme": ASHBY}) as c:
            return await ashby.fetch_list(c, "acme", "Acme", cfg)
    ps = run(go())
    assert len(ps) == 1
    p = ps[0]
    assert p.location == "US-REMOTE; Denver, Colorado" and p.workplace == "remote" and p.country == "United States"
    assert (p.comp_min, p.comp_max) == (165000, 185000)


def test_workday_dates_are_marked_coarse():
    async def go():
        def handler(request):
            return httpx.Response(200, json=WORKDAY)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await workday.fetch_list(c, "acme.wd5.myworkdayjobs.com|acme|External", "Acme", cfg)
    ps = run(go())
    assert len(ps) == 1 and ps[0].posted_precise is False and ps[0].native_id == "/job/Remote/SE_1"


def test_url_parsing_and_slugs():
    assert parse_job_url("https://job-boards.greenhouse.io/acme/jobs/101?gh_src=x") == \
        {"source": "greenhouse", "board": "acme", "native_id": "101"}
    assert parse_job_url("https://jobs.lever.co/acme/aaaaaaaa-0000-0000-0000-000000000001/apply")["source"] == "lever"
    assert parse_job_url("https://www.linkedin.com/jobs/view/123") is None
    assert slugs("Class Technologies")[:2] == ["classtechnologies", "class-technologies"]
    assert "when" not in slugs("When I Work")
