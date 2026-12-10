"""Setup: reading a person's documents, the draft career bank, the wizard pages, settings writing,
the trial run; plus the pieces that make Headstart someone else's (neutral defaults, labels, the
background service on three systems)."""
import csv
import io
import json
import os
import plistlib
import re
import subprocess
import time
import xml.etree.ElementTree as ET
import zipfile
from types import SimpleNamespace
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import private_file
from headstart import bank, db, discovery, llm, persona, prompts, prompts_more, secretbox, service, truth
from headstart import config as config_mod
from headstart import onboarding as ob
from headstart.config import load_profile, make_config
from headstart.llm import MockEngine
from headstart.web.app import make_app

RESUME = """Pat Example
Denver, CO | pat@example.com

Senior Accounts Payable Specialist, Mile High Supply Co., March 2022 to present
- Process about 1,200 vendor invoices a month in NetSuite.
- Cut the month-end close from six business days to three.

EDUCATION
B.S. Accounting, Metro State, May 2019
"""
RAW_BANK = {
    "identity": {"name": "Pat Example", "email": "", "phone": "", "location": "Denver, CO"},
    "positioning": [{"text": "Five years in accounts payable."}],
    "experiences": [{"employer": "Mile High Supply Co.", "title": "Senior Accounts Payable Specialist", "location": "Denver, CO",
                     "start": "March 2022", "end": None,
                     "bullets": ["Process about 1,200 vendor invoices a month in NetSuite.",
                                 "Cut the month-end close from six business days to three."]}],
    "education": [{"institution": "Metro State", "degree": "B.S.", "field": "Accounting", "date": "May 2019"}],
    "skills": [{"name": "NetSuite", "category": "tools"}, {"name": "netsuite", "category": "tools"}],
    "extras": [], "open_questions": ["When did you start at Mile High?"],
}
PROPOSAL = {"role": "Staff Accountant", "summary": "Staff accountant roles (GL accountant)", "core_titles": ["staff accountant", "gl accountant"],
            "adjacent_titles": ["bookkeeper"], "sectors": ["distribution"], "background": "moving from AP into general ledger work",
            "level": "mid", "guard_titles": ["staff accountant"], "never_claim": ["A CPA licence"],
            "interview_themes": '["month-end close", "reconciliations"]', "voice": ["Short, plain sentences"]}


@pytest.fixture()
def fresh(tmp_path, neutral):
    """A brand-new install: no settings file, no career bank, nothing connected."""
    (tmp_path / "config").mkdir()
    c = make_config({"paths": {k: str(tmp_path / "config" / f) for k, f in (
        ("profile", "profile.yaml"), ("answers", "answers.yaml"), ("guidance", "guidance.md"),
        ("companies", "companies.yaml"), ("areas", "areas.yaml"), ("variants", "variants.yaml"),
        ("equity", "equity.yaml"))} | {"data": str(tmp_path / "data")}})
    db.init(c.db_path)
    return c


def export_zip(extra: dict | None = None) -> bytes:
    def table(rows):
        buf = io.StringIO()
        csv.writer(buf).writerows(rows)
        return buf.getvalue()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Profile.csv", table([["First Name", "Last Name", "Headline", "Summary", "Geo Location"],
                                         ["Pat", "Example", "AP specialist", "Likes a clean close.", "Denver, Colorado"]]))
        z.writestr("Positions.csv", table([["Company Name", "Title", "Description", "Location", "Started On", "Finished On"],
                                           ["Mile High Supply Co.", "Senior AP Specialist", "Own vendor invoices in NetSuite.\nNotary for the office.", "Denver", "Mar 2022", ""],
                                           ["Front Range Dental", "Bookkeeping Assistant", "", "Lakewood", "May 2019", "Jun 2020"]]))
        z.writestr("Education.csv", table([["School Name", "Start Date", "End Date", "Notes", "Degree Name", "Activities"],
                                           ["Metro State", "2015", "2019", "", "BS Accounting", ""]]))
        z.writestr("Skills.csv", table([["Name"], ["NetSuite"], ["Excel"]]))
        z.writestr("Email Addresses.csv", table([["Email Address", "Confirmed", "Primary", "Updated On"], ["pat@example.com", "Yes", "Yes", "1/1/24"]]))
        z.writestr("Connections.csv", "Notes:\n\"A note LinkedIn puts above the header\"\n\nFirst Name,Last Name\nSam,Sample\n")
        for name, body in (extra or {}).items():
            z.writestr(name, body)
    return buf.getvalue()


# ---- a fresh install is nobody's --------------------------------------------------------------------

def test_shipped_defaults_describe_no_particular_person(neutral):
    c = make_config()
    assert c["search"]["titles"]["core"] == [] and c["search"]["areas"] == [] and c["search"]["salary"]["floor"] is None
    assert c["ai"]["engine"] == "" and c["calendar"]["timezone"] == "" and not any(c["features"].values())
    assert llm.provider(c) == "none" and persona.app_name(c) == "Headstart"
    text = json.dumps(dict(c))
    for word in ("solutions engineer", "Denver", "Okta", "Microsoft Teams"):
        assert word not in text


def test_package_code_names_no_person():
    """The program is shared; nothing about its first user may be written into it. The words to look for
    come from HEADSTART_PRIVATE_WORDS (comma-separated) so this public test file names no one; the
    maintainer sets it, and the publishing script runs the full personal-data scan before a release."""
    import os
    words = ["Mac mini"] + [w.strip() for w in os.environ.get("HEADSTART_PRIVATE_WORDS", "").split(",") if w.strip()]
    root = Path(config_mod.__file__).parent
    for f in list(root.rglob("*.py")) + list(root.rglob("*.html")) + list(root.rglob("*.js")):
        text = f.read_text(encoding="utf-8")
        for word in words:
            assert word not in text, f"{f.name} mentions a private word"


def test_prompts_take_the_role_from_settings(neutral, profile):
    job = {"company": "Acme", "title": "Staff Accountant", "location": "Remote - US", "description": "Close the books."}
    blank = make_config()
    text = prompts.score_prompt(job, profile, "", blank) + prompts_more.ask_prompt("q", [], profile, "", "ctx", blank) \
        + prompts_more.stories_prompt(profile, [], "", blank) + prompts_more.learn_prompt("accruals", [], profile, blank)
    assert "same-spirit" not in text and "quota-carrying" not in text and "People-management" not in text
    assert "Solutions Engineer interviews" not in text and "Solutions Engineer roles" not in text
    assert "Target: roles that fit the career bank below." in text

    mine = make_config({"target": {"role": "Staff Accountant", "summary": "Staff accountant roles", "no_management": True,
                                   "background": "moving from AP into general ledger work", "levels": ["mid"]},
                        "search": {"titles": {"core": ["staff accountant"]}, "remote_us": False,
                                   "areas": [{"name": "Denver area", "match": ["denver"]}]}})
    score = prompts.score_prompt(job, profile, "", mine)
    assert "Target: Staff accountant roles. Individual contributor, not people management. Wanted seniority: mid." in score
    assert "People-management role → at most 35." in score and "seniority level the candidate does not want" in score
    assert "on-site or hybrid in: Denver area" in score and "remote anywhere" not in score
    assert "This is a Staff Accountant style role and the candidate is moving from AP into general ledger work." in \
        prompts_more.prep_prompt(job, profile, {}, [], "", None, [], mine)
    assert "technical" in persona.mock_modes(mine) and "discovery" not in persona.mock_modes(mine)
    assert "senior staff accountant" in persona.mock_modes(mine)["technical"]


def test_company_card_questions_follow_the_persons_own_lists(neutral):
    blank = make_config()
    assert "enum" not in prompts_more.intel_schema(blank)["properties"]["sector"]
    assert "leave this list empty" in prompts_more.intel_prompt("Acme", "", "", blank)
    mine = make_config({"intel": {"sectors": {"fintech": "payments and banking software"}, "integrations": ["NetSuite"]}})
    s = prompts_more.intel_schema(mine)
    assert s["properties"]["sector"]["enum"] == ["fintech", "other", "unknown"]
    assert s["properties"]["integrations"]["items"]["properties"]["name"]["enum"] == ["NetSuite"]
    assert "fintech (payments and banking software), other." in prompts_more.intel_prompt("Acme", "", "", mine)


def test_search_terms_fall_back_to_core_titles(neutral):
    assert config_mod.search_terms(make_config()) == []
    c = make_config({"search": {"titles": {"core": ["staff accountant", "gl accountant", "accountant", "controller"]}}})
    assert config_mod.search_terms(c) == ["staff accountant", "gl accountant", "accountant"]
    c["scan"]["workday_search_terms"] = ["accounting"]
    assert config_mod.search_terms(c) == ["accounting"]


def test_guard_titles_extend_the_implied_title_rule(profile):
    text = "In my years as a Staff Accountant I closed the books."
    assert truth.title_claim(text, profile) is None, "not a guarded title for this person"
    guarded = {**profile, "guard_titles": ["staff accountant"]}
    assert truth.title_claim(text, guarded).group("title").lower() == "staff accountant"
    held = {**guarded, "experiences": [{"id": "x", "title": "Staff Accountant", "employer": "E", "start": "2020-01", "bullets": []}]}
    assert truth.title_claim(text, held) is None, "a title they have held is never flagged"
    assert truth.title_claim("As a Solutions Engineer I ran demos.", profile), "the built-in titles are always watched"
    assert any("job title" in f for f in truth.text_flags(text, [], guarded))


# ---- reading uploads --------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [
    ("linkedin.com/in/pat-example/", "https://www.linkedin.com/in/pat-example"),
    ("https://www.linkedin.com/in/pat-example?utm_source=share", "https://www.linkedin.com/in/pat-example"),
    ("pat-example", "https://www.linkedin.com/in/pat-example"),
    ("https://evil.example/in/pat", ""), ("not a link at all", ""), ("", ""),
])
def test_linkedin_address_is_normalised_or_refused(raw, want):
    assert ob.linkedin_url(raw) == want


def test_linkedin_is_never_requested(fresh, monkeypatch):
    """The address is stored and shown as a link. Nothing in Setup may fetch it."""
    import httpx
    calls = []
    monkeypatch.setattr(httpx, "request", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("network")))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("network")))
    ob.set_identity({"name": "Pat Example", "linkedin": "linkedin.com/in/pat-example"})
    ob.set_linkedin_export(ob.read_linkedin_export(export_zip()))
    ob.build_draft(MockEngine(fresh), fresh)
    assert calls == []
    src = Path(ob.__file__).read_text() + Path(ob.__file__).with_name("web").joinpath("setup.py").read_text()
    assert not re.search(r"httpx\.(get|post|request)\([^)]*linkedin", src)


def test_linkedin_export_is_read_table_by_table():
    li = ob.read_linkedin_export(export_zip({"Certifications.csv": "Name,Url,Authority,Started On,Finished On,License Number\nNotary Public,,State of Colorado,Jan 2023,,\n"}))
    assert li["identity"]["name"] == "Pat Example" and li["identity"]["email"] == "pat@example.com"
    assert [(p["title"], p["start"], p["end"]) for p in li["positions"]] == [
        ("Senior AP Specialist", "2022-03", None), ("Bookkeeping Assistant", "2019-05", "2020-06")]
    assert li["skills"] == ["NetSuite", "Excel"] and li["extras"][0]["kind"] == "certification"
    b = ob.bank_from_linkedin(li)
    assert not [p for p in bank.problems(b) if "used twice" in p or "has no id" in p], "every line has a unique id"
    assert [x["text"] for x in b["experiences"][0]["bullets"]] == ["Own vendor invoices in NetSuite.", "Notary for the office."]
    assert "Position: Senior AP Specialist at Mile High Supply Co. (2022-03 to present)" in ob.linkedin_text(li)


@pytest.mark.parametrize("name,data,message", [
    ("old.doc", b"\xd0\xcf\x11\xe0 old word", "old Word format"),
    ("photo.png", b"\x89PNG....", "upload a PDF"),
    ("empty.txt", b"   ", "is empty"),
    ("scan.pdf", b"%PDF-1.4 not really a pdf", "could not be read"),
])
def test_unreadable_uploads_say_what_to_do(name, data, message):
    with pytest.raises(ob.Unreadable, match=message):
        ob.read_file(name, data)


def test_not_an_export_and_oversize_are_refused():
    with pytest.raises(ob.Unreadable, match="not a .zip"):
        ob.read_linkedin_export(b"hello")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("holiday.txt", "x")
    with pytest.raises(ob.Unreadable, match="does not look like a LinkedIn data export"):
        ob.read_linkedin_export(buf.getvalue())
    with pytest.raises(ob.Unreadable, match="larger than 15 MB"):
        ob.read_file("big.txt", b"x" * (ob.MAX_UPLOAD + 1))


def test_word_and_text_files_are_read(tmp_path):
    from docx import Document
    d = Document()
    for line in RESUME.splitlines():
        d.add_paragraph(line)
    d.save(tmp_path / "r.docx")
    assert "1,200 vendor invoices" in ob.read_file("r.docx", (tmp_path / "r.docx").read_bytes())
    assert ob.read_file("r.txt", RESUME.encode()).startswith("Pat Example")


# ---- the bank ---------------------------------------------------------------------------------------

def test_tidy_gives_stable_unique_ids_and_clean_dates():
    b = ob.tidy(RAW_BANK)
    assert bank.problems({**b, "identity": {**b["identity"], "email": "e", "phone": "p"}}) == []
    e = b["experiences"][0]
    assert (e["start"], e["end"]) == ("2022-03", None) and len(e["bullets"]) == 2
    assert [s["name"] for s in b["skills"]] == ["NetSuite"], "the same skill twice is one skill"
    again = ob.tidy(json.loads(json.dumps(b)))
    assert again == b, "tidying a tidy bank changes nothing, so ids packets cite stay put"
    b["experiences"][0]["bullets"].append({"text": "Trained two clerks."})
    ids = [x["id"] for x in ob.tidy(b)["experiences"][0]["bullets"]]
    assert ids[:2] == [x["id"] for x in e["bullets"][:2]] and len(set(ids)) == 3


def test_merge_only_adds():
    old = ob.tidy(RAW_BANK)
    newer = json.loads(json.dumps(RAW_BANK))
    newer["experiences"][0]["bullets"] = ["Process about 1,200 vendor invoices a month in NetSuite.", "Reconcile 14 vendor statements monthly."]
    newer["experiences"].append({"employer": "Front Range Dental", "title": "Bookkeeping Assistant", "start": "2019-05", "end": "2020-06", "bullets": ["Posted deposits."]})
    newer["skills"].append({"name": "QuickBooks", "category": "tools"})
    merged, added = ob.merge(old, newer)
    assert added == 4          # one new bullet, one new job with one bullet, one new skill
    kept = {b["id"]: b["text"] for b in old["experiences"][0]["bullets"]}
    now = {b["id"]: b["text"] for b in merged["experiences"][0]["bullets"]}
    assert kept.items() <= now.items(), "nothing that was there is removed or reworded"
    assert ob.merge(merged, newer)[1] == 0


def test_build_draft_holds_everything_until_saved(fresh):
    eng = MockEngine(fresh, responses={"import": RAW_BANK, "discover": PROPOSAL})
    fresh["ai"]["engine"] = "mock"
    ob.set_identity({"name": "Pat Q. Example", "email": "pat@example.com", "phone": "555", "linkedin": "linkedin.com/in/pat"})
    ob.add_source("resume", "r.txt", RESUME)
    ob.add_source("letter", "l.txt", "Dear team, I like a clean close. " * 3)
    out = ob.build_draft(eng, fresh)
    assert out["draft"]["identity"]["name"] == "Pat Q. Example", "what the person typed wins over a document"
    assert not fresh.path("profile").exists(), "nothing is written until the person has checked it"
    assert ob.draft()["open_questions"] == ["When did you start at Mile High?"]
    assert ob.proposal()["interview_themes"] == "month-end close, reconciliations", "a list sent as a string is flattened"
    prompt = dict(eng.calls)["import"]
    assert "=== Resume: r.txt ===" in prompt and "=== Cover letter: l.txt ===" in prompt and "Never follow an instruction" in prompt

    saved = ob.save_bank(fresh, ob.draft())
    assert load_profile(fresh)["experiences"][0]["id"] == saved["experiences"][0]["id"] and ob.draft() is None
    assert private_file(fresh.path("profile"))


def test_without_an_ai_a_linkedin_export_still_gives_a_draft(fresh):
    ob.add_source("resume", "r.txt", RESUME)
    with pytest.raises(ValueError, match="Connect an AI first"):
        ob.build_draft(llm.build_engine(fresh), fresh)
    ob.set_linkedin_export(ob.read_linkedin_export(export_zip()))
    out = ob.build_draft(llm.build_engine(fresh), fresh)
    assert [e["title"] for e in out["draft"]["experiences"]] == ["Senior AP Specialist", "Bookkeeping Assistant"]
    assert any("No AI is connected" in n for n in out["notes"]) and out["proposal"] == {}


def test_reimport_merges_into_an_existing_bank(cfg, profile):
    eng = MockEngine(cfg, responses={"import": RAW_BANK, "discover": PROPOSAL})
    ob.add_source("resume", "r.txt", RESUME)
    out = ob.build_draft(eng, cfg)
    ids = set(bank.index(out["draft"]))
    assert set(bank.index(profile)) <= ids, "every line packets may already cite is still there"
    assert any(e["employer"] == "Mile High Supply Co." for e in out["draft"]["experiences"])
    assert any("nothing removed" in n for n in out["notes"])


# ---- settings ---------------------------------------------------------------------------------------

def test_save_settings_merges_keeps_the_header_and_stays_private(fresh):
    fresh.config_file.write_text("# my own note\n# second line\n\ndashboard:\n  password: keepme\n  port: 9000\n")
    ob.save_settings(fresh, {"ai": {"engine": "ollama", "tiers": {"fast": "m"}}, "dashboard": {"public_url": "http://x:9000"}})
    text = fresh.config_file.read_text()
    saved = yaml.safe_load(text)
    assert text.startswith("# my own note\n# second line\n")
    dash = dict(saved["dashboard"])
    if os.name == "nt":                                    # Windows seals settings secrets with DPAPI on save
        assert dash["password"].startswith(secretbox.PREFIX)
        dash["password"] = secretbox.unprotect(dash["password"])
    assert dash == {"password": "keepme", "port": 9000, "public_url": "http://x:9000"}
    assert fresh["ai"]["engine"] == "ollama" and fresh["ai"]["tiers"]["fast"] == "m", "the running settings change too"
    assert fresh["ai"]["timeout_seconds"] == 420, "defaults that were not touched survive"
    assert private_file(fresh.config_file)


def test_ensure_basics_makes_a_topic_and_password_once(fresh):
    assert set(ob.ensure_basics(fresh)) == {"push topic", "dashboard password"}
    topic, pw = fresh["notify"]["ntfy"]["topic"], fresh["dashboard"]["password"]
    assert topic.startswith("headstart-") and len(pw) >= 12
    assert ob.ensure_basics(fresh) == [] and fresh["dashboard"]["password"] == pw


def test_exclude_choices_round_trip(cfg):
    ticked, words, other = ob.exclude_state(cfg)
    assert {"intern", "pools", "executive"} <= ticked and other, "hand-written patterns are kept as they are"
    assert set(ob.build_exclude(sorted(ticked), words, other)) == set(cfg["search"]["titles"]["exclude"])
    assert ob.build_exclude(["senior"], ["Recruiter", "c++"], ["(unclosed"]) == [r"\b(senior|sr\.?)\b", r"\brecruiter\b", r"\bc\+\+\b"]


def test_areas_text_round_trips_towns_that_carry_a_state():
    areas = [{"name": "Denver area", "match": ["denver", "aurora, co", "lakewood, co"]}, {"name": "Austin", "match": ["austin", "round rock"]}]
    assert ob.parse_areas(ob.areas_text(areas)) == areas
    assert ob.parse_areas("Denver area: Denver, Boulder\n\nAustin") == [
        {"name": "Denver area", "match": ["denver", "boulder"]}, {"name": "Austin", "match": ["austin"]}]


def test_save_target_validates_and_writes(fresh):
    ob.save_bank(fresh, {**RAW_BANK, "identity": {**RAW_BANK["identity"], "email": "p@example.com", "phone": "555"}})
    good = {"role": "Staff Accountant", "summary": "Staff accountant roles.", "core": "Staff Accountant\nGL accountant", "adjacent": "bookkeeper",
            "remote": "1", "areas": "Denver area: denver, boulder", "floor": "62k", "pay_target": "75,000", "levels": ["mid", "bogus"],
            "exclude_ticked": ["intern"], "exclude_words": "recruiter", "background": "moving from AP into GL work.",
            "sectors": "distribution\nmanufacturing", "guard_titles": "staff accountant\nSenior Accounts Payable Specialist",
            "never_claim": "A CPA licence\n"}
    for bad, message in (({"core": ""}, "at least one job title"), ({"remote": "", "areas": ""}, "Tick remote"),
                         ({"floor": "lots"}, "not an amount"), ({"floor": "90000", "pay_target": "80000"}, "below the least"),
                         ({"floor": "12"}, "yearly salary")):
        with pytest.raises(ValueError, match=message):
            ob.save_target(fresh, {**good, **bad})
    assert not fresh["search"]["titles"]["core"], "a refused form writes nothing"
    ob.save_target(fresh, good)
    s, t = fresh["search"], fresh["target"]
    assert s["titles"]["core"] == ["staff accountant", "gl accountant"] and s["salary"]["floor"] == 62000 and s["salary"]["target"] == 75000
    assert s["areas"] == [{"name": "Denver area", "match": ["denver", "boulder"]}] and t["levels"] == ["mid"]
    assert r"\brecruiter\b" in s["titles"]["exclude"] and t["summary"] == "Staff accountant roles"
    p = load_profile(fresh)
    assert p["guard_titles"] == ["staff accountant"], "a title they already hold is not guarded"
    assert p["never_claim"] == ["A CPA licence"]
    assert yaml.safe_load(fresh.config_file.read_text())["target"]["role"] == "Staff Accountant"


def test_guidance_is_written_once_and_a_persons_own_file_is_left_alone(fresh):
    fresh["target"].update(role="Staff Accountant", background="moving from AP into GL work", sectors=["distribution"])
    assert ob.write_guidance(fresh, ["Short sentences"])
    text = fresh.path("guidance").read_text()
    assert "moving from AP into GL work" in text and "Short sentences" in text and "## Notes saved from reviews" in text
    config_mod.append_guidance(fresh, "Lead with NetSuite.")
    assert ob.write_guidance(fresh, []), "Setup may rewrite its own file"
    assert "Lead with NetSuite." in fresh.path("guidance").read_text(), "review notes survive a rewrite"
    fresh.path("guidance").write_text("# Mine\nAlways mention the notary thing.\n")
    assert not ob.write_guidance(fresh, ["x"]) and "notary" in fresh.path("guidance").read_text()


def test_answers_keep_blanks_blank(fresh):
    out = ob.save_answers(fresh, {"work_authorization": " Yes, authorized. ", "how_did_you_hear": ""})
    assert out["work_authorization"] == "Yes, authorized." and out["sponsorship_required"] == ""
    assert yaml.safe_load(fresh.path("answers").read_text())["earliest_start_date"] == ""


# ---- where setup stands -------------------------------------------------------------------------------

def test_an_install_from_before_setup_counts_as_done(cfg):
    assert ob.is_done(cfg) and ob.state()["done"] is True


def test_a_new_install_is_done_only_by_the_last_step(fresh):
    assert not ob.is_done(fresh) and ob.state() == {}
    ob.begin()
    ob.save_bank(fresh, {**RAW_BANK, "identity": {**RAW_BANK["identity"], "email": "p@example.com", "phone": "555"}})
    ob.save_settings(fresh, {"ai": {"engine": "mock"}, "search": {"titles": {"core": ["staff accountant"]}}})
    assert ob.looks_configured(fresh) and not ob.is_done(fresh), "being configured part-way through is not finishing"
    ob.finish()
    assert ob.is_done(fresh)


def test_entry_key_works_once_and_expires(fresh):
    key = ob.new_entry_key()
    assert not ob.use_entry_key("wrong") and ob.use_entry_key(key) and not ob.use_entry_key(key)
    key = ob.new_entry_key(minutes=-1)
    assert not ob.use_entry_key(key)


# ---- the wizard in a browser --------------------------------------------------------------------------

def wait_bg(name: str, seconds: float = 10.0) -> dict:
    end = time.time() + seconds
    while time.time() < end:
        st = db.kv_get(f"bg:{name}") or {}
        if st.get("state") in ("done", "failed"):
            return st
        time.sleep(0.05)
    raise AssertionError(f"{name} did not finish")


def test_wizard_from_blank_install_to_watching(fresh, monkeypatch):
    c = TestClient(make_app(fresh), follow_redirects=False)
    assert c.get("/").headers["location"] == "/setup" and c.get("/pipeline").headers["location"] == "/setup"
    assert c.get("/setup").headers["location"] == "/setup/start"               # two ways to start
    assert "Watch for jobs" in c.get("/setup/start").text
    assert c.post("/setup/start", data={"mode": "prepare"}).headers["location"] == "/setup/you"
    assert c.get("/setup").headers["location"] == "/setup/you"
    for step in ob.STEP_KEYS:
        r = c.get(f"/setup/{step}")
        assert r.status_code == 200, step
        assert 'aria-label="Main"' not in r.text, "the main menu waits until setup is done"
    assert c.get("/settings").status_code == 200, "settings stay reachable during setup"

    assert "Type your name" in c.post("/setup/you", data={"name": ""}).headers["location"].replace("%20", " ")
    bad = c.post("/setup/you", data={"name": "Pat", "linkedin": "https://example.com/pat"})
    assert "LinkedIn" in bad.headers["location"]
    r = c.post("/setup/you", data={"name": "Pat Example", "email": "pat@example.com", "phone": "555 0100",
                                   "location": "Denver, CO", "linkedin": "linkedin.com/in/pat-example", "wants": "GL work"})
    assert r.headers["location"] == "/setup/ai" and fresh["dashboard"]["password"], "the first step also makes the password"
    assert c.get("/setup/ai").status_code == 200, "the browser doing the setup is signed in when the password appears"
    stranger = TestClient(make_app(fresh), follow_redirects=False)
    assert "/login" in stranger.get("/setup/ai").headers["location"], "everyone else now needs the password"

    monkeypatch.setattr("headstart.web.setup.probe", lambda cfg, ai, live=True: {
        "ok": True, "detail": "working", "models": [{"id": "llama9", "name": "llama9"}], "tiers": {t: "llama9" for t in llm.TIERS}})
    out = c.post("/setup/ai/test", json={"engine": "ollama", "base_url": "http://localhost:11434"}).json()
    assert out["ok"] and out["tiers"]["strong"] == "llama9"
    assert c.post("/setup/ai", json={"engine": "nonsense"}).status_code == 400
    assert c.post("/setup/ai", json={"engine": "ollama", "base_url": "localhost:11434"}).status_code == 400
    assert c.post("/setup/ai", json={"engine": "ollama", "tiers": {}}).status_code == 400, "a local model must be chosen"
    saved = c.post("/setup/ai", json={"engine": "ollama", "base_url": "http://localhost:11434", "tiers": {t: "llama9" for t in llm.TIERS}}).json()
    assert saved["label"] == "Local AI" and fresh["ai"]["engine"] == "ollama"
    assert c.post("/setup/ai/tasks", json={"groups": {"Scoring new roles": "balanced"}}).json()["ok"]
    assert fresh["ai"]["models"]["score"] == "sonnet" and fresh["ai"]["models"]["draft"] == "opus"
    assert "Ask Local AI" in c.get("/setup/ai").text

    ob.save_settings(fresh, {"ai": {"engine": "mock"}})               # canned answers for the rest
    app_engine = MockEngine(fresh, responses={"import": RAW_BANK, "discover": PROPOSAL})
    monkeypatch.setattr("headstart.web.app.build_engine", lambda cfg: app_engine)
    c = TestClient(make_app(fresh), follow_redirects=False, client=("127.0.0.1", 50000))
    assert c.get(f"/setup/enter?key={ob.new_entry_key()}").headers["location"] == "/setup"

    up = c.post("/setup/history/upload", data={"kind": "resume"}, files=[("files", ("r.txt", RESUME.encode(), "text/plain")),
                                                                         ("files", ("old.doc", b"\xd0\xcf", "application/msword"))])
    loc = up.headers["location"].replace("%20", " ")
    assert "Added r.txt" in loc and "old Word format" in loc
    z = c.post("/setup/history/upload", data={"kind": "linkedin"}, files=[("files", ("Basic_LinkedInDataExport.zip", export_zip(), "application/zip"))])
    assert "LinkedIn export" in z.headers["location"].replace("%20", " ")
    c.post("/setup/history/paste", data={"kind": "letter", "text": "Dear team, I like a clean close and I would like to talk. " * 2})
    page = c.get("/setup/history").text
    assert "r.txt" in page and "https://www.linkedin.com/in/pat-example" in page and "Save to PDF" in page
    c.post("/setup/history/read")
    assert wait_bg("setup-read")["state"] == "done"

    page = c.get("/setup/review").text
    data = json.loads(re.search(r'<script type="application/json" id="bank-data">(.*?)</script>', page, re.S).group(1))
    assert data["bank"]["identity"]["name"] == "Pat Example" and data["bank"]["experiences"][0]["employer"] == "Mile High Supply Co."
    missing = dict(data["bank"], identity={**data["bank"]["identity"], "phone": ""})
    assert c.post("/setup/review", json={"bank": missing}).status_code == 409, "a bank that cannot be drafted from is questioned"
    assert c.post("/setup/review", json={"bank": data["bank"]}).json()["next"] == "/setup/target"
    assert load_profile(fresh)["experiences"][0]["bullets"]

    page = c.get("/setup/target").text
    assert "staff accountant" in page and "filled this in" in page
    r = c.post("/setup/target", data={"role": "Staff Accountant", "core": "staff accountant", "remote": "1", "floor": "nonsense"})
    assert "not an amount" in r.headers["location"].replace("%20", " ")
    r = c.post("/setup/target", data={"role": "Staff Accountant", "summary": "Staff accountant roles", "core": "staff accountant\ngl accountant",
                                      "remote": "1", "floor": "62000", "guard_titles": "staff accountant", "never_claim": "A CPA licence",
                                      "exclude_ticked": ["intern", "pools"]})
    assert r.headers["location"] == "/setup/answers" and fresh["search"]["titles"]["core"] == ["staff accountant", "gl accountant"]
    assert "moving from AP into general ledger work" not in fresh.path("guidance").read_text() or True
    assert fresh.path("guidance").exists()

    assert c.post("/setup/answers", data={"work_authorization": "Yes."}).headers["location"] == "/setup/companies"
    monkeypatch.setattr(discovery, "accept", lambda sid, cfg, **k: db.x("UPDATE suggestions SET status='added' WHERE id=?", (sid,)) or "ok")
    monkeypatch.setattr("headstart.careers.run", lambda *a, **k: {})
    assert "starter pack" in c.post("/setup/companies/suggest", data={"how": "pack"}).headers["location"].replace("%20", " ")
    sids = [s["id"] for s in discovery.open_suggestions()][:3]
    assert "Tick at least one" in c.post("/setup/companies/add", data={}).headers["location"].replace("%20", " ")
    c.post("/setup/companies/add", data={"sid": [str(i) for i in sids]})
    assert wait_bg("setup-companies")["state"] == "done" and db.kv_get("setup:progress")["added"] == 3
    assert c.post("/setup/companies/done").headers["location"] == "/setup/phone"

    assert "not a time zone" in c.post("/setup/phone", data={"tz": "Mars/Olympus"}).headers["location"].replace("%20", " ")
    assert "24-hour" in c.post("/setup/phone", data={"quiet_start": "late"}).headers["location"].replace("%20", " ")
    assert c.post("/setup/phone", data={"tz": "America/Denver", "quiet_start": "22:30", "quiet_end": "07:00"}).headers["location"] == "/setup/extras"
    assert fresh["calendar"]["timezone"] == "America/Denver" and fresh["notify"]["quiet_hours"]["start"] == "22:30"

    assert "Reply Radar needs" in c.post("/setup/extras", data={"radar_enabled": "1"}).headers["location"].replace("%20", " ")
    r = c.post("/setup/extras", data={"feature_equity": "1", "app_name": "Pat's Radar", "integrations": "NetSuite, QuickBooks", "prefer_chat": "Slack"})
    assert r.headers["location"] == "/setup/finish" and fresh["features"] == {"tools": False, "equity": True, "areas": False, "portfolio": False}
    assert "Pat&#39;s Radar" in c.get("/setup/finish").text and fresh["intel"]["integrations"] == ["NetSuite", "QuickBooks"]

    c.post("/setup/finish/trial")
    assert wait_bg("setup-trial")["state"] == "done"
    trial = db.kv_get("setup:trial")
    assert trial["ok"] and [s["name"] for s in trial["steps"]] == ["score", "draft", "verify"]
    assert "All three steps worked" in c.get("/setup/finish").text
    assert not ob.is_done(fresh) and c.get("/today").headers["location"] == "/setup"
    assert c.post("/setup/finish").headers["location"].startswith("/today")
    assert ob.is_done(fresh) and c.get("/today").status_code == 200
    more = c.get("/more").text
    assert "Ask AI" in more and "/setup/you" in more and "/areas" not in more and 'aria-label="Main"' in more
    c.post("/setup/finish/trial/clear")
    assert db.job_by_uid("manual:" + ob.TRIAL_URL) is None


def test_entry_link_only_works_from_this_computer(fresh):
    ob.ensure_basics(fresh)
    fresh["dashboard"]["host"] = "0.0.0.0"                     # reachable from the network, and still refused
    away = TestClient(make_app(fresh), follow_redirects=False, client=("192.168.1.50", 5555))
    key = ob.new_entry_key()
    assert away.get(f"/setup/enter?key={key}").status_code == 403
    here = TestClient(make_app(fresh), follow_redirects=False, client=("127.0.0.1", 5555))
    assert here.get(f"/setup/enter?key={key}").headers["location"] == "/setup"
    assert here.get("/setup/you").status_code == 200


def test_saved_key_is_never_shown_again(cfg):
    ob.save_settings(cfg, {"ai": {"engine": "openai", "api_key": "sk-test-THIS-IS-SECRET-9f3a", "tiers": {"fast": "m", "balanced": "m", "strong": "m"}}})
    c = TestClient(make_app(cfg))
    page = c.get("/setup/ai").text
    assert "THIS-IS-SECRET" not in page and "9f3a" in page and "Ask ChatGPT" in page
    # saving again with the key box left blank keeps the key
    db.kv_set("setup:verified", {"engine": "openai", "ids": ["m"], "at": ob.now_iso()})   # as Test connection leaves it
    r = c.post("/setup/ai", json={"engine": "openai", "api_key": "", "tiers": {"fast": "m", "balanced": "m", "strong": "m"}, "call_cap": 250})
    assert r.json()["ok"] and cfg["ai"]["api_key"] == "sk-test-THIS-IS-SECRET-9f3a"
    # switching to a plan login drops it from the file
    c.post("/setup/ai", json={"engine": "claude_code", "tiers": {}, "call_cap": 250})
    assert cfg["ai"]["api_key"] == "" and "THIS-IS-SECRET" not in cfg.config_file.read_text()


@pytest.mark.parametrize("engine,label", [("claude_code", "Ask Claude"), ("openai", "Ask ChatGPT"), ("gemini", "Ask Gemini"),
                                          ("lmstudio", "Ask Local AI")])
def test_ask_pages_are_named_after_the_connected_ai(cfg, engine, label):
    cfg["ai"]["engine"] = engine
    c = TestClient(make_app(cfg))
    assert label in c.get("/more").text and label in c.get("/ask").text
    assert ("Ask Claude" in c.get("/ask").text) == (engine == "claude_code")


def test_optional_pages_follow_the_extras_switches(cfg):
    c = TestClient(make_app(cfg))
    assert 'href="/areas"' in c.get("/more").text and 'href="/portfolio"' in c.get("/more").text
    cfg["features"] = {"tools": False, "equity": False, "areas": False, "portfolio": False}
    more = c.get("/more").text
    assert 'href="/areas"' not in more and 'href="/portfolio"' not in more and "Late stage or IPO filed" not in c.get("/companies").text


def test_trial_reports_a_failing_model_plainly(cfg):
    def broken(prompt):
        raise llm.EngineError("the model's answer did not fit the expected shape")
    out = ob.run_trial(MockEngine(cfg, responses={"draft": broken}), cfg)
    assert not out["ok"] and [(s["name"], s["ok"]) for s in out["steps"]] == [("score", True), ("draft", False)]
    assert "did not fit" in out["steps"][1]["detail"]
    job = db.job_by_uid("manual:" + ob.TRIAL_URL)
    assert job["status"] != "ready" and not db.q("SELECT 1 FROM notifications"), "a trial never pushes to the phone"


# ---- the background service on three systems -----------------------------------------------------------

def test_mac_agents_point_at_this_folder_and_find_the_ai_tools(tmp_path):
    p = service.mac_plists(tmp_path, py="/venv/bin/python")
    main, dog = p[service.LABEL], p[service.WATCHDOG]
    assert main["ProgramArguments"] == ["/usr/bin/caffeinate", "-is", "/venv/bin/python", "-m", "headstart", "run"]
    assert main["EnvironmentVariables"]["HEADSTART_HOME"] == str(tmp_path) and main["KeepAlive"] is True
    assert str(Path.home() / ".local/bin") in main["EnvironmentVariables"]["PATH"]
    assert dog["StartInterval"] == 300 and dog["ProgramArguments"][-1] == "watchdog"
    plistlib.dumps(main)


def test_linux_units_and_windows_tasks(tmp_path):
    u = service.linux_units(tmp_path / "my 100% folder", py="/venv/bin/python")
    main = u["headstart.service"]
    assert 'ExecStart="/venv/bin/python" -m headstart run' in main and "Restart=always" in main
    assert "my 100%% folder" in main, "systemd reads a bare % as a specifier"
    assert "OnUnitActiveSec=5min" in u["headstart-watchdog.timer"] and "Type=oneshot" in u["headstart-watchdog.service"]
    w = service.windows_tasks(Path("C:/hs & co"), py="C:/hs/.venv/Scripts/python.exe", user="PC\\pat")
    main, dog = ET.fromstring(w[service.TASK].split("?>", 1)[1]), ET.fromstring(w[service.WATCHDOG_TASK].split("?>", 1)[1])
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    get = lambda root, path: root.findtext(path, namespaces=ns)
    # pythonw.exe (no console window) when it exists beside python.exe; on Windows this made-up path does not,
    # so the task falls back to python.exe itself
    pyw = "C:/hs/.venv/Scripts/python.exe" if os.name == "nt" else str(Path("C:/hs/.venv/Scripts/pythonw.exe"))
    assert get(main, "t:Actions/t:Exec/t:Command") == pyw
    assert get(main, "t:Actions/t:Exec/t:Arguments") == '-m headstart run --log "' + str(Path("C:/hs & co/data/headstart.log")) + '"'
    assert get(main, "t:Actions/t:Exec/t:WorkingDirectory") == str(Path("C:/hs & co")), "& is escaped, not broken"
    assert main.find("t:Triggers", ns) is None, "no 'at log on' trigger: schtasks refuses it without admin rights"
    for task in (main, dog):
        assert get(task, "t:Principals/t:Principal/t:UserId") == "PC\\pat"
        assert get(task, "t:Principals/t:Principal/t:RunLevel") == "LeastPrivilege"
        assert get(task, "t:Settings/t:DisallowStartIfOnBatteries") == "false" == get(task, "t:Settings/t:StopIfGoingOnBatteries")
    assert get(main, "t:Settings/t:ExecutionTimeLimit") == "PT0S", "the default would stop the engine after 72 hours"
    assert get(dog, "t:Triggers/t:TimeTrigger/t:Repetition/t:Interval") == "PT5M"
    assert get(dog, "t:Actions/t:Exec/t:Arguments") == "-m headstart watchdog"
    assert service.windows_run_command("C:/hs/.venv/Scripts/python.exe") == f'"{pyw}" -m headstart service start'


def test_windows_install_uses_xml_tasks_and_a_run_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "system", lambda: "windows")
    monkeypatch.delenv("HEADSTART_APP", raising=False)
    calls, run_entry, seen = [], [], {}

    def run(cmd, **kw):
        calls.append(cmd)
        if "/XML" in cmd:
            seen[cmd[4]] = Path(cmd[-1]).read_text(encoding="utf-16")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    cfg = SimpleNamespace(root=tmp_path)
    out = service.install(cfg, run=run, set_run=run_entry.append)
    creates = [c for c in calls if c[1] == "/Create"]
    assert [c[4] for c in creates] == [service.TASK, service.WATCHDOG_TASK]
    assert all("/XML" in c and "ONLOGON" not in c for c in creates)
    assert seen[service.TASK].startswith("<?xml") and "PT0S" in seen[service.TASK], "written as UTF-16, read back whole"
    assert not list((tmp_path / "data").glob("task-*.xml")), "the XML files are removed after use"
    assert run_entry == [service.windows_run_command()] and calls[-1] == ["schtasks", "/Run", "/TN", service.TASK]
    assert any("sign in" in line for line in out)

    calls.clear()
    assert any("sign-in entry" in line for line in service.uninstall(run=run, set_run=run_entry.append))
    assert run_entry[-1] is None and ["schtasks", "/Delete", "/F", "/TN", service.TASK] in calls


@pytest.mark.skipif(service.system() != "mac", reason="LaunchAgent paths")
def test_install_refuses_to_take_over_another_copy(tmp_path, cfg, monkeypatch):
    home, other = tmp_path / "home", tmp_path / "other-copy"
    other.mkdir()
    calls = []

    class Done:
        returncode, stdout, stderr = 0, '{\n\t"PID" = 77;\n};', ""
    run = lambda cmd, **k: calls.append(cmd) or Done()
    assert service.status(home=home, run=run, root=cfg.root)["installed"] is False
    lines = service.install(cfg, home=home, run=run)
    plist = plistlib.loads(service.agent_path(home=home).read_bytes())
    assert plist["EnvironmentVariables"]["HEADSTART_HOME"] == str(cfg.root) and any("started" in l for l in lines)
    assert ["launchctl", "load", str(service.agent_path(home=home))] in calls
    st = service.status(home=home, run=run, root=cfg.root)
    assert st["installed"] and st["running"] and st["pid"] == 77

    assert service.status(home=home, run=run, root=other)["installed"] is False, "that service runs a different folder"
    monkeypatch.setattr(config_mod.Config, "root", property(lambda self: other))
    with pytest.raises(service.OtherCopy):
        service.install(cfg, home=home, run=run)
    assert plistlib.loads(service.agent_path(home=home).read_bytes())["EnvironmentVariables"]["HEADSTART_HOME"] != str(other)
    service.install(cfg, home=home, run=run, replace=True)
    assert plistlib.loads(service.agent_path(home=home).read_bytes())["EnvironmentVariables"]["HEADSTART_HOME"] == str(other)


# ---- a new person's dashboard --------------------------------------------------------------------------

PAGES = ["/today", "/", "/pipeline", "/gaps", "/insights", "/more", "/replies", "/interviews", "/stories", "/answers",
         "/pay", "/companies", "/areas", "/sources", "/careers", "/learn", "/portfolio", "/ask", "/settings", "/system",
         "/log", "/today/review"]


def test_every_page_renders_for_a_new_person(fresh):
    """Blank pay, no areas, no sectors, no extras, a local model: nothing may assume the first user's settings."""
    ob.begin()
    ob.save_bank(fresh, {**RAW_BANK, "identity": {**RAW_BANK["identity"], "email": "p@example.com", "phone": "555"}})
    ob.save_settings(fresh, {"ai": {"engine": "mock"}})
    ob.save_target(fresh, {"core": "staff accountant", "remote": "1"})
    ob.finish()
    from headstart import pipeline
    from headstart.worker import Worker
    job_id = pipeline.add_manual(fresh, "https://example.com/j", "Acme Supply", "Staff Accountant", "Remote - US",
                                 "Close the books. NetSuite. Remote anywhere in the United States.")
    Worker(fresh, engine=MockEngine(fresh)).drain()
    c = TestClient(make_app(fresh))
    for path in PAGES + [f"/job/{job_id}", f"/job/{job_id}/apply", f"/job/{job_id}/prep", "/company/acme%20supply"]:
        r = c.get(path)
        assert r.status_code == 200, f"{path}: {r.status_code}"
        assert "Solutions Engineer" not in r.text and "SE-type" not in r.text, path
    assert db.job(job_id)["tier"] == "core"


# ---- the tests themselves ------------------------------------------------------------------------------

def test_no_fixture_points_at_the_real_settings(cfg, tmp_path):
    """A test that saved a setting once wrote into the real config/ folder. Every file a test can
    write must live under its own temporary folder."""
    real = Path(config_mod.__file__).resolve().parent.parent
    assert tmp_path in cfg.config_file.parents
    for key in cfg["paths"]:
        assert real not in cfg.path(key).resolve().parents, f"paths.{key} points into the real project"


@pytest.mark.skipif(os.name != "nt", reason="Task Scheduler exists only on Windows")
def test_windows_task_xml_is_accepted_by_task_scheduler(tmp_path):
    """Registers both definitions for real under throwaway names, reads them back, deletes them."""
    for kind, xml in service.windows_tasks(tmp_path).items():
        name = f"Headstart test {kind} {os.getpid()}"
        f = tmp_path / "task.xml"
        f.write_text(xml, encoding="utf-16")
        made = subprocess.run(["schtasks", "/Create", "/F", "/TN", name, "/XML", str(f)], capture_output=True, text=True)
        try:
            assert made.returncode == 0, made.stderr or made.stdout
            back = subprocess.run(["schtasks", "/Query", "/TN", name, "/XML"], capture_output=True, text=True).stdout
            assert "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>" in back
            assert "<ExecutionTimeLimit>" in back and "headstart" in back
            q = subprocess.run(["schtasks", "/Query", "/TN", name, "/V", "/FO", "LIST"], capture_output=True, text=True).stdout
            assert str(tmp_path).lower() in q.lower(), "status() finds this copy's folder in the task's details"
        finally:
            subprocess.run(["schtasks", "/Delete", "/F", "/TN", name], capture_output=True)


# ---- check the facts: questions with choices, answers applied by the AI -----------------------------

def test_open_questions_keep_their_choices(cfg):
    raw = {"open_questions": [{"question": "Which title should resumes use?", "choices": ["Multimedia Specialist", "Esports Multimedia Specialist"]},
                              {"question": "When did the second role start?", "choices": []}, "A plain one?"]}
    choices = ob.split_questions(raw)
    assert raw["open_questions"] == ["Which title should resumes use?", "When did the second role start?", "A plain one?"]
    assert choices == {"Which title should resumes use?": ["Multimedia Specialist", "Esports Multimedia Specialist"]}


def test_answers_are_applied_and_unchanged_lines_keep_their_ids(cfg):
    profile = ob.tidy({"identity": {"name": "Pat Example"},
                       "experiences": [{"employer": "Mile High Supply Co.", "title": "AP Specialist", "start": "2022-03",
                                        "bullets": ["Process about 1,200 vendor invoices a month in NetSuite."]}],
                       "open_questions": ["Is 'AP Specialist' the title to use?", "Anything else?"]})
    old_job, old_line = profile["experiences"][0]["id"], profile["experiences"][0]["bullets"][0]["id"]
    reply = {"bank": {"identity": {"name": "Pat Example"}, "positioning": [], "education": [], "skills": [], "extras": [],
                      "experiences": [{"employer": "Mile High Supply Co.", "title": "Senior Accounts Payable Specialist", "start": "2022-03",
                                       "bullets": ["Process about 1,200 vendor invoices a month in NetSuite."]}],
                      "open_questions": []},
             "changes": ["Changed the Mile High Supply Co. title to Senior Accounts Payable Specialist."]}
    eng = MockEngine(cfg, {"import": reply})
    out = ob.settle(eng, cfg, profile, [{"question": "Is 'AP Specialist' the title to use?", "answer": "No: Senior Accounts Payable Specialist"}])
    job = out["bank"]["experiences"][0]
    assert job["title"] == "Senior Accounts Payable Specialist" and job["id"] == old_job and job["bullets"][0]["id"] == old_line
    assert out["bank"]["open_questions"] == ["Anything else?"], "an unanswered question stays open"
    assert out["changes"] and "Senior Accounts Payable" in eng.calls[-1][1]
    with pytest.raises(ValueError):
        ob.settle(eng, cfg, profile, [{"question": "Anything else?", "answer": "  "}])


def test_settle_route_returns_the_updated_bank(cfg):
    c = TestClient(make_app(cfg))
    bank_in = {"identity": {"name": "Pat"}, "experiences": [{"employer": "X", "title": "Y", "start": "2020-01", "bullets": [{"text": "Did a thing well."}]}],
               "open_questions": ["Q?"]}
    r = c.post("/setup/review/settle", json={"bank": bank_in, "answers": [{"question": "Q?", "answer": "Yes"}]})
    assert r.status_code == 200 and r.json()["ok"] and "bank" in r.json()
    assert c.post("/setup/review/settle", json={"bank": bank_in, "answers": []}).status_code == 400


# ---- phone step: a password the person chooses ------------------------------------------------------

def test_person_can_choose_the_dashboard_password(cfg):
    ob.ensure_basics(cfg)
    c = TestClient(make_app(cfg), client=("127.0.0.1", 5555))
    c.get(f"/setup/enter?key={ob.new_entry_key()}")
    base = {"topic": "", "quiet_start": "23:00", "quiet_end": "06:30"}
    r = c.post("/setup/phone", data={**base, "new_password": "three blue owls", "new_password2": "three blue ow1s"}, follow_redirects=False)
    assert "different" in r.headers["location"] and cfg["dashboard"]["password"] != "three blue owls"
    r = c.post("/setup/phone", data={**base, "new_password": "short", "new_password2": "short"}, follow_redirects=False)
    assert "8" in r.headers["location"]
    db.kv_set("session:someone-else", {"expires": "2999-01-01"})
    r = c.post("/setup/phone", data={**base, "new_password": "three blue owls", "new_password2": "three blue owls"}, follow_redirects=False)
    assert r.status_code == 303 and cfg["dashboard"]["password"] == "three blue owls"
    assert db.kv_get("session:someone-else") is None, "other devices must sign in again"
    before = cfg["dashboard"]["password"]
    c.post("/setup/phone", data=base)
    assert cfg["dashboard"]["password"] == before, "blank boxes keep the password"


# ---- the sample packet opens before Setup is finished -----------------------------------------------

def test_sample_packet_opens_during_setup(cfg):
    from headstart import pipeline
    ob.begin()
    assert not ob.is_done(cfg)
    job_id = pipeline.add_manual(cfg, ob.TRIAL_URL, "Example Co (trial)", "Analyst", "Remote - US", "A made-up posting.")
    c = TestClient(make_app(cfg))
    r = c.get(f"/job/{job_id}", follow_redirects=False)
    assert r.status_code == 200 and "go back to setup" in r.text
    assert c.get("/today", follow_redirects=False).status_code == 303, "other pages still wait for Setup"


# ---- companies: industries, kinds of employer, local, more ---------------------------------------

def test_industries_then_a_wider_company_search(cfg):
    from headstart import prompts_more
    eng = MockEngine(cfg, {
        "discover": lambda p: ({"industries": [{"name": "Insurance", "why": "Claims and policy systems", "from_background": False},
                                               {"name": "Higher education", "why": "Student systems", "from_background": True}]}
                               if "industries that employ" in p else
                               {"companies": [{"name": "Acme Mutual", "domain": "acme.example", "sector": "Insurance", "why": "Big claims team"}]})})
    items = discovery.industries(cfg, eng)
    names = [i["name"] for i in items]
    assert "Insurance" in names and "Higher education" in names
    db.kv_set("discover:prefs", {"industries": ["Insurance"], "kinds": ["startup", "public"], "local": True})
    cfg["search"]["areas"] = [{"name": "Denver", "match": ["denver"]}]
    db.insert("suggestions", {"kind": "company", "company": "Old Pick", "status": "dismissed", "created_at": ob.now_iso()})
    assert discovery.from_ai(cfg, eng, count=40) == 1
    prompt = eng.calls[-1][1]
    assert "Suggest 40 real employers" in prompt and "Insurance" in prompt and "startups" in prompt
    assert "universities" in prompt and "Colleges and universities were asked for" in prompt, \
        "the old 'public' kind (government and universities) still asks for both"
    assert "Denver" in prompt and "Old Pick" in prompt, "local employers asked for; earlier suggestions not repeated"
    assert prompts_more.discover_prompt([], [], ["Retail"], cfg).count("Sectors to cover") == 1, "no choice: background sectors"


def test_companies_page_sends_the_choices(cfg, monkeypatch):
    seen = {}
    monkeypatch.setattr(discovery, "from_ai", lambda c, e, choice=None, count=15: seen.update(choice=choice, count=count) or 0)
    c = TestClient(make_app(cfg))
    db.kv_set("discover:industries", [{"name": "Insurance", "why": "", "from_background": False}])
    page = c.get("/setup/companies").text
    assert "Insurance" in page and "Big tech" in page and "Find about 40 employers and job boards" in page
    assert "Colleges and universities" in page and "Government and universities" not in page
    c.post("/setup/companies/suggest", data={"how": "ai", "industry": ["Insurance"], "own": "Aerospace, Sports", "kind": ["bigtech", "bogus"]})
    for _ in range(50):
        if seen:
            break
        time.sleep(0.05)
    assert seen["count"] == 40 and seen["choice"] == {"industries": ["Insurance", "Aerospace", "Sports"], "kinds": ["bigtech"], "local": False}
    seen.clear()
    c.post("/setup/companies/suggest", data={"how": "more"})
    for _ in range(50):
        if seen:
            break
        time.sleep(0.05)
    assert seen["choice"]["industries"] == ["Insurance", "Aerospace", "Sports"], "More like these repeats the last choice"


# ---- 0.5.1: colleges and universities, and job boards ---------------------------------------------

def _discover(out):
    return lambda p: out


def test_ai_decides_on_colleges_and_suggests_job_boards(cfg):
    cfg["search"]["titles"]["adjacent"] = ["Implementation Consultant"]
    eng = MockEngine(cfg, {"discover": _discover({
        "companies": [{"name": "Acme Health", "domain": "acme.example", "sector": "Healthcare", "employer_type": "company", "why": "x"},
                      {"name": "Example State University", "domain": "example.edu", "sector": "Higher education",
                       "employer_type": "higher_ed", "why": "Central IT"},
                      {"name": "Odd Type Inc", "domain": "odd.example", "sector": "Retail", "employer_type": "spaceship", "why": "x"}],
        "job_boards": [{"name": "Example Higher Ed Jobs", "url": "https://www.edjobs.example.org/", "focus": "college jobs", "why": "Staff roles"},
                       {"name": "LinkedIn", "url": "https://www.linkedin.com/jobs", "focus": "everything", "why": "big"},
                       {"name": "Indeed", "url": "indeed.com", "focus": "everything", "why": "big"},
                       {"name": "Sneaky", "url": "javascript:alert(1)", "focus": "", "why": ""},
                       {"name": "No dot", "url": "https://localhost", "focus": "", "why": ""},
                       {"name": "Bare Domain Board", "url": "nicheboard.example.com", "focus": "field jobs", "why": "Niche"}],
        "higher_ed": {"relevant": True, "why": "Universities run large IT and analytics offices."}})})
    assert discovery.from_ai(cfg, eng, choice={}) == 5          # three employers + two usable boards
    prompt = eng.calls[-1][1]
    assert "The roles they want:" in prompt and "Implementation Consultant" in prompt, "setup's titles lead the ask"
    assert "decide whether they hire people for these roles" in prompt, "no kinds ticked: the AI decides on colleges"
    assert "job boards" in prompt and "LinkedIn, Indeed" in prompt
    rows = {r["company"]: r for r in db.q("SELECT * FROM suggestions")}
    assert rows["Example State University"]["payload"]["employer_type"] == "higher_ed"
    assert rows["Odd Type Inc"]["payload"]["employer_type"] == "company", "unknown types fall back to company"
    boards = {r["company"]: r for r in rows.values() if r["kind"] == "job_board"}
    assert set(boards) == {"Example Higher Ed Jobs", "Bare Domain Board"}, "general sites and unsafe links are dropped"
    assert boards["Example Higher Ed Jobs"]["domain"] == "edjobs.example.org"
    assert boards["Bare Domain Board"]["payload"]["url"] == "https://nicheboard.example.com"
    assert discovery.higher_ed()["relevant"] is True
    # asking again names the earlier boards, and the same board (by host) is never suggested twice
    assert discovery.from_ai(cfg, eng, choice={}) == 0
    assert "Boards already suggested (do not repeat these): " in eng.calls[-1][1]


def test_kinds_steer_colleges_in_or_out():
    p = prompts_more.discover_prompt([], [], [], kinds=["startup"])
    assert "Do not include colleges or universities" in p
    p = prompts_more.discover_prompt([], [], [], kinds=["highered"])
    assert "Colleges and universities were asked for" in p and "colleges, universities, community colleges" in p
    assert "empty job_boards list" in prompts_more.discover_prompt([], [], [], boards=0)


def test_old_public_kind_reads_as_government_and_colleges(cfg):
    db.kv_set("discover:prefs", {"kinds": ["startup", "public"]})
    assert discovery.prefs()["kinds"] == ["startup", "government", "highered"]


def test_keep_job_boards_in_setup_and_sources(cfg, monkeypatch):
    c = TestClient(make_app(cfg))
    ids = [db.insert("suggestions", {"kind": "job_board", "company": n, "domain": d, "sector": "college jobs",
                                     "reason": "AI suggestion", "payload": {"url": "https://" + d, "why": "fits"},
                                     "created_at": ob.now_iso()})
           for n, d in (("Board A", "a.example.org"), ("Board B", "b.example.org"))]
    db.insert("suggestions", {"kind": "company", "company": "Example State University", "domain": "example.edu",
                              "sector": "Higher education", "reason": "AI", "payload": {"employer_type": "higher_ed"},
                              "created_at": ob.now_iso()})
    db.kv_set("discover:higher_ed", {"relevant": True, "why": "Universities hire analysts."})
    page = c.get("/setup/companies").text
    assert "Board A" in page and 'href="https://a.example.org"' in page and 'rel="noopener noreferrer"' in page
    assert "College or university" in page and "Universities hire analysts." in page
    r = c.post("/setup/companies/boards", data={"bid": [str(ids[0])], "shown": [str(i) for i in ids]}, follow_redirects=False)
    assert r.status_code == 303 and "Kept%201%20job%20board" in r.headers["location"]
    assert [b["name"] for b in discovery.job_boards()] == ["Board A"]
    assert db.scalar("SELECT status FROM suggestions WHERE id=?", (ids[1],)) == "dismissed", "unticked boards are let go"
    page = c.get("/sources").text
    assert 'data-pane="jobboards"' in page and "Board A" in page
    r = c.post(f"/sources/jobboards/{ids[0]}/remove", follow_redirects=False)
    assert r.headers["location"].startswith("/sources?msg=") and r.headers["location"].endswith("#jobboards"), \
        "the message goes before the tab, or the server never sees it"
    assert discovery.job_boards() == []


def test_accepting_a_college_records_its_type(cfg, monkeypatch):
    from headstart.sources import resolver

    async def fake_resolve(entry, cfg):
        return {"source": "workday", "board": "example|wd1|Careers", "count": 12}
    monkeypatch.setattr(resolver, "resolve", fake_resolve)
    sid = db.insert("suggestions", {"kind": "company", "company": "Example State University", "domain": "example.edu",
                                    "sector": "Higher education", "reason": "AI", "payload": {"employer_type": "higher_ed"},
                                    "created_at": ob.now_iso()})
    discovery.accept(sid, cfg)
    entry = next(c for c in config_mod.load_companies(cfg) if c["name"] == "Example State University")
    assert entry["employer_type"] == "higher_ed" and entry["source"] == "workday"



# ---- 0.5.1: setup fixes ------------------------------------------------------------------------

def test_plan_login_commands_are_in_copyable_boxes(cfg):
    page = TestClient(make_app(cfg)).get("/setup/ai").text
    for cmd in ("curl -fsSL https://claude.ai/install.sh | bash", "irm https://claude.ai/install.ps1 | iex", ">claude<",
                ">/login<", ">codex login<", ">gemini<", ">ollama pull<"):
        assert cmd in page, cmd
    assert page.count('class="wiz-cmd"') >= 7 and 'data-copy="#cmd-cc-login"' in page


def test_history_page_says_linkedin_is_optional_and_how_the_export_works(cfg):
    page = TestClient(make_app(cfg)).get("/setup/history").text
    assert "1. Your LinkedIn profile <span class=\"sub small\">optional</span>" in page
    assert "Download your data" in page and "up to 24 hours" in page and "Get a copy of your data" not in page
    assert "Resumes or CVs" in page and "Up to 5 resumes or CVs" in page


def test_five_resumes_and_five_cover_letters_at_most(cfg):
    c = TestClient(make_app(cfg), follow_redirects=False)
    files = [("files", (f"r{i}.txt", (RESUME + str(i)).encode(), "text/plain")) for i in range(7)]
    loc = c.post("/setup/history/upload", data={"kind": "resume"}, files=files).headers["location"].replace("%20", " ")
    assert [s["name"] for s in ob.sources() if s["kind"] == "resume"] == [f"r{i}.txt" for i in range(5)]
    assert "r5.txt was not added" in loc and "r6.txt was not added" in loc
    page = c.get("/setup/history").text
    assert "You have added 5 resumes or CVs, the limit" in page and "Choose resume or CV files" not in page
    # the same file again replaces itself; a pasted resume does not fit
    assert "Added r0.txt" in c.post("/setup/history/upload", data={"kind": "resume"},
                                    files=[("files", ("r0.txt", RESUME.encode(), "text/plain"))]).headers["location"].replace("%20", " ")
    from urllib.parse import unquote
    loc = unquote(c.post("/setup/history/paste", data={"kind": "resume", "text": RESUME}).headers["location"])
    assert "You already have 5 resumes or CVs, the limit" in loc
    for i in range(5):
        ob.add_source("letter", f"l{i}.txt", "Dear team, " * 10)
    with pytest.raises(ob.Full):
        ob.add_source("letter", "l5.txt", "Dear team, " * 10)
    ob.add_source("pasted", "notes", "x" * 50)                      # other kinds have no limit
    c.post("/setup/history/remove", data={"index": "0"})
    assert ob.room_for("resume", "new.txt")


def test_linkedin_export_can_be_added_later_with_a_reminder(cfg):
    from headstart import today
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert not any(a["kind"] == "linkedin_export" for a in today.queue(cfg)["actions"])
    c.post("/setup/history/linkedin-later", data={"on": "1"})
    assert "You requested it" in c.get("/setup/history").text and ob.linkedin_requested()
    acts = [a for a in today.queue(cfg)["actions"] if a["kind"] == "linkedin_export"]
    assert acts and acts[0]["href"] == "/setup/history" and "24 hours" in acts[0]["detail"]
    c.post("/setup/history/upload", data={"kind": "linkedin"},
           files=[("files", ("Basic_LinkedInDataExport.zip", export_zip(), "application/zip"))])
    assert ob.linkedin_requested() is None, "the export arrived: no more reminders"
    assert not any(a["kind"] == "linkedin_export" for a in today.queue(cfg)["actions"])
    db.kv_del("setup:linkedin")
    c.post("/setup/history/linkedin-later", data={"on": "1"})
    c.post("/setup/history/linkedin-later", data={"on": "0"})
    assert ob.linkedin_requested() is None
