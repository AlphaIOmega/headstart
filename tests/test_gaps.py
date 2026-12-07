"""Gap review: the deck, the interview, and the rule checks before a line enters the bank."""
import pytest
from fastapi.testclient import TestClient

from headstart import gaps, pipeline
from headstart.config import load_profile
from headstart.llm import MockEngine
from headstart.web.app import make_app
from headstart.worker import Worker

DESC = "Run technical discovery and demos. Salesforce experience required. Remote anywhere in the United States."


@pytest.fixture()
def scored(cfg):
    job_id = pipeline.add_manual(cfg, "https://example.com/j", "Acme", "Solutions Engineer", "Remote - US", DESC)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    return job_id


def test_deck_lists_unsupported_keywords(cfg, scored):
    cards, reviewed = gaps.deck()
    terms = {c["term"] for c in cards}
    assert "Salesforce" in terms and "REST APIs" not in terms
    sf = next(c for c in cards if c["term"] == "Salesforce")
    assert sf["jobs"][0]["company"] == "Acme" and reviewed == []


def test_cant_and_reopen(cfg, scored):
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.post("/gaps/cant", data={"term": "Salesforce"}).json() == {"ok": True}
    cards, reviewed = gaps.deck()
    assert "Salesforce" not in {x["term"] for x in cards}
    assert reviewed[0]["status"] == "cant"
    assert c.post("/gaps/reopen", data={"term": "salesforce "}).status_code == 303
    assert "Salesforce" in {x["term"] for x in gaps.deck()[0]}


def test_interview_asks_then_settles_and_saves_to_bank(cfg, scored):
    c = TestClient(make_app(cfg))
    opening = {"q": "What have you done?", "a": "Ran the Salesforce sandbox for our 40-person advising team"}
    r = c.post("/gaps/interview", json={"term": "Salesforce", "thread": [opening]}).json()
    assert r["questions"] and not r["complete"] and r["round"] == 1
    assert r["draft"][0]["text"].startswith("Ran the Salesforce sandbox") and r["draft"][0]["warnings"] == []
    r = c.post("/gaps/interview", json={"term": "Salesforce", "thread": [
        opening, {"q": r["questions"][0], "a": "About 40 advisors"}]}).json()
    assert r["complete"] and r["questions"] == [] and r["round"] == 2

    # a number the candidate never said is caught; saving anyway is an explicit choice
    line = {"text": "Ran the Salesforce sandbox for 60 advisors.", "experience_id": "hosp"}
    r = c.post("/gaps/save", json={"term": "Salesforce", "lines": [line]})
    assert r.status_code == 409 and "60" in r.json()["warnings"][0]

    line["text"] = "Ran the Salesforce sandbox for a 40-person advising team."
    r = c.post("/gaps/save", json={"term": "Salesforce", "lines": [line]})
    assert r.status_code == 200
    lid = r.json()["saved"][0]
    uni = next(e for e in load_profile(cfg)["experiences"] if e["id"] == "hosp")
    saved = next(b for b in uni["bullets"] if b["id"] == lid)
    assert saved["text"] == line["text"] and saved["gap"] == "Salesforce"
    cards, reviewed = gaps.deck()
    assert "Salesforce" not in {x["term"] for x in cards} and reviewed[0]["saved"] == [lid]
    assert c.get("/gaps").status_code == 200


def test_checks_catch_titles_and_new_names(cfg, profile):
    thread = [{"q": "", "a": "I evaluated three vendors' proofs of concept"}]
    w = gaps.check("Evaluated proofs of concept in Tableau as a Solutions Engineer.", thread, profile)
    assert any("Tableau" in x for x in w) and any("job title" in x for x in w)
    assert gaps.check("Evaluated three vendors' proofs of concept.", thread, profile) == []


def test_facts_without_a_job_go_to_confirmed_facts(cfg, scored):
    gaps.interview("Salesforce", [{"q": "", "a": "Took a Salesforce admin course"}], MockEngine(cfg), cfg)
    out = gaps.save("Salesforce", [{"text": "Took a Salesforce admin course.", "experience_id": ""}], cfg)
    facts = load_profile(cfg)["confirmed_facts"]
    assert facts[-1]["id"] == out["saved"][0] and facts[-1]["text"] == "Took a Salesforce admin course."


def test_interview_needs_an_answer(cfg, scored):
    c = TestClient(make_app(cfg))
    r = c.post("/gaps/interview", json={"term": "Salesforce", "thread": [{"q": "x", "a": "  "}]})
    assert r.status_code == 400


def test_deck_leads_with_gaps_that_hold_roles_just_under_the_auto_draft_line(cfg):
    """Two roles at 55 and 58 ask for Tableau; three strong roles (70+) ask for Kubernetes. Tableau goes
    first: those roles wait for a tap, and closing the gap is what gets the next one drafted unasked."""
    from headstart import db
    from headstart.util import now_iso

    def role(i, score, term):
        db.insert("jobs", {"uid": f"g{i}", "source": "greenhouse", "board": "b", "company": f"Co{i}",
                           "title": "Solutions Engineer", "first_seen_at": now_iso(), "status": "new",
                           "fit_score": score, "fit": {"score": score, "keywords": [term], "keywords_in_bank": []}})
    for i, s in enumerate((72, 75, 81)):
        role(i, s, "Kubernetes")
    for i, s in enumerate((55, 58), start=10):
        role(i, s, "Tableau")
    role(20, 60, "Snowflake")                                    # at the line: already drafts by itself
    cards, _ = gaps.deck(cfg)
    assert [c["term"] for c in cards] == ["Tableau", "Kubernetes", "Snowflake"]
    assert [c["near"] for c in cards] == [2, 0, 0]
    cfg["ai"]["auto_draft_min_fit"] = 50                          # the line moves, and so does the order
    assert [c["term"] for c in gaps.deck(cfg)[0]] == ["Kubernetes", "Tableau", "Snowflake"]   # plain most-asked
    assert [c["term"] for c in gaps.deck()[0]][0] == "Tableau"    # without settings: the 50/60 defaults
