"""Task-specific help (design brief experiment): "Suggest a rewrite for this line" and "Explain this
requirement". They say what goes to the AI, return the sources, save nothing themselves (a used suggestion is an
ordinary edit, tracked the same way), and fall back to the manual way without an AI."""
import pytest
from fastapi.testclient import TestClient

from headstart import db, pipeline, truth
from headstart.llm import MockEngine
from headstart.web.app import make_app
from headstart.worker import Worker
from tests.helpers import latest_id

DESC = ("Run technical discovery and demos with hospital IT teams. Experience with single sign-on and identity "
        "platforms such as Okta is required. 2+ years in a customer-facing pre-sales role is required.")


@pytest.fixture()
def job(cfg):
    jid = pipeline.add_manual(cfg, "https://example.com/1", "Acme", "Solutions Engineer", "Remote - US", DESC)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    return jid


def flag_a_line(job_id):
    p = db.latest_packet(job_id)
    key = next(i["key"] for i in truth.packet_items(p) if i["key"].startswith("exp:"))
    t = p.get("truth") or {}
    t.setdefault("flags", []).append({"key": key, "level": "block", "kind": "unsupported",
                                      "message": "not backed by the cited entries", "resolved": None})
    db.update("packets", p["id"], {"truth": t})
    return key, truth.line_hash(db.latest_packet(job_id), key)


def test_a_suggested_rewrite_is_shown_with_its_sources_and_saves_nothing(cfg, job):
    c = TestClient(make_app(cfg, worker=Worker(cfg, engine=MockEngine(cfg))))
    key, h = flag_a_line(job)
    assert "Suggest a rewrite" in c.get(f"/job/{job}").text
    before = db.latest_packet(job)
    r = c.post(f"/job/{job}/suggest", data={"key": key, "base": h, "packet_id": latest_id(job)},
               headers={"Accept": "application/json"}).json()
    assert r["ok"] and r["text"] and r["sources"] and r["problems"] == []
    assert "career-bank entr" in r["sent"] and r["ai"]
    after = db.latest_packet(job)
    assert after["resume"] == before["resume"] and after.get("truth") == before.get("truth")   # nothing saved
    e = c.post(f"/job/{job}/edit", data={"key": key, "text": r["text"], "base": h, "packet_id": latest_id(job),
                                         "suggested": "1"}, headers={"Accept": "application/json"}).json()
    assert e["ok"] and e["cleared"] >= 1
    assert db.q1("SELECT detail FROM events WHERE kind='edited' ORDER BY id DESC")["detail"].endswith("(from a suggested rewrite)")
    assert db.scalar("SELECT COUNT(*) FROM events WHERE kind='suggested_rewrite'") == 1


def test_without_an_ai_the_helpers_offer_the_manual_way(cfg, job):
    key, h = flag_a_line(job)
    cfg["ai"]["engine"] = "none"
    c = TestClient(make_app(cfg))
    r = c.post(f"/job/{job}/suggest", data={"key": key, "base": h, "packet_id": latest_id(job)})
    assert r.status_code == 409 and r.json()["manual"] and "Edit the line yourself" in r.json()["message"]
    item = db.job(job)["fit"]["must_haves"][0]["item"]
    r = c.post(f"/job/{job}/explain-requirement", data={"item": item})
    assert r.status_code == 409 and "posting's own words" in r.json()["message"]


def test_explain_this_requirement_returns_meaning_and_evidence(cfg, job):
    c = TestClient(make_app(cfg, worker=Worker(cfg, engine=MockEngine(cfg))))
    musts = db.job(job)["fit"]["must_haves"]
    html = c.get(f"/job/{job}").text
    assert ("Explain this requirement" in html) == any(m.get("verdict") != "met" for m in musts)
    r = c.post(f"/job/{job}/explain-requirement", data={"item": musts[0]["item"]}).json()
    assert r["ok"] and r["meaning"] and "not a judgement" not in r["meaning"] and r["sent"].startswith("this requirement")
    assert c.post(f"/job/{job}/explain-requirement", data={"item": "something it never asked"}).status_code == 400


def test_the_helpers_are_desktop_only(cfg):
    from headstart import security
    assert not security.remote_may("POST", "/job/3/suggest")
    assert not security.remote_may("POST", "/job/3/explain-requirement")


def test_the_packet_tab_lists_lines_to_check_with_links_to_each(cfg, job):
    c = TestClient(make_app(cfg))
    key, _ = flag_a_line(job)
    html = c.get(f"/job/{job}").text
    anchor = "line-" + key.replace(":", "-")
    assert 'aria-label="Lines to check before approval"' in html and f'href="#{anchor}"' in html
    assert f'id="{anchor}"' in html and "not backed by the cited entries" in html


def test_today_jumps_straight_to_the_first_disputed_line(cfg, job):
    from headstart import today
    key, _ = flag_a_line(job)
    item = next(a for a in today.actions(cfg, today.queue(cfg)) if a["kind"] == "claims")
    assert item["action"] == "Jump to first claim" and item["href"].endswith("#line-" + key.replace(":", "-"))
