"""The features after "applied" and around the search: replies, follow-ups, interviews, prep,
company cards, analytics, variants, ATS read-back, answers, discovery, areas, pay, Today,
learning, portfolio, ops and security."""
import base64
import json
import time
from datetime import datetime, timedelta

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import pushes
from headstart import (analytics, answerlib, areas, atscheck, db, discovery, followup, intel, interviews, learning,
                       ops, pay, periodic, pipeline, portfolio, prep, radar, security, today, truth, variants)
from headstart.config import load_profile, save_companies
from headstart.llm import MockEngine
from headstart.util import iso_in, now_iso
from headstart.web.app import make_app
from headstart.worker import Worker

DESC = "Run technical discovery and demos. Remote anywhere in the United States. We use Slack and Google Meet every day."


@pytest.fixture()
def engine(cfg):
    return MockEngine(cfg)


@pytest.fixture()
def applied(cfg, engine):
    """A role that has been drafted, approved and submitted."""
    job_id = pipeline.add_manual(cfg, "https://example.com/j", "Acme Health", "Solutions Engineer", "Remote - US", DESC)
    Worker(cfg, engine=engine).drain()
    db.update("jobs", job_id, {"status": "applied", "applied_at": iso_in(days=-3), "follow_up_at": iso_in(days=4)})
    return job_id


# ---- truth on free text -----------------------------------------------------------

def test_text_flags_catch_new_numbers_titles_and_bad_ids(profile):
    assert truth.text_flags("Audited roughly 40 SSO integrations.", ["hosp-audit"], profile) == []
    f = truth.text_flags("Audited 70 integrations as a Solutions Engineer.", ["hosp-audit", "nope"], profile)
    assert any("70" in x for x in f) and any("nope" in x for x in f) and any("job title" in x for x in f)
    assert truth.text_flags("We spoke about 3 regions.", [], profile, extra_pool="3 regions") == []


# ---- Reply Radar ---------------------------------------------------------------------

def test_rule_classification():
    assert radar.rule_kind("Your application", "We have decided to move forward with other candidates.")[0] == "rejection"
    assert radar.rule_kind("Next steps", "Could you share your availability to schedule an interview with the team?")[0] == "interview"
    assert radar.rule_kind("Hello", "Our recruiter would like to set up a time for an initial call.")[0] == "screen"
    assert radar.rule_kind("Thanks", "Thank you for applying to Acme!")[0] == "ack"
    assert radar.rule_kind("Offer", "We are pleased to extend an offer")[0] == "offer"
    assert radar.rule_kind("Newsletter", "Our product update")[0] is None


def test_reply_matched_confirmed_and_stops_follow_ups(cfg, applied, engine):
    unrelated = radar.ingest({"msg_id": "<1>", "sender": "Bank <a@bank.com>", "subject": "Statement",
                              "snippet": "Your statement is ready"}, cfg, engine)
    assert unrelated is None and not db.q("SELECT * FROM emails")
    row = radar.ingest({"msg_id": "<2>", "sender": "Acme Health Talent <jobs@acme.example>",
                        "subject": "Solutions Engineer at Acme Health",
                        "snippet": "Thanks for your interest. Could you share your availability to schedule an interview with the hiring manager?"},
                       cfg, engine)
    assert row["kind"] == "interview" and row["job_id"] == applied and row["status"] == "pending"
    assert radar.ingest({"msg_id": "<2>", "sender": "x", "subject": "Acme Health", "snippet": ""}, cfg, engine) is None
    assert pushes("reply")
    job = radar.confirm(row["id"])
    assert job["outcome"] == "interview" and job["follow_up_at"] is None
    assert db.scalar("SELECT COUNT(*) FROM tasks WHERE kind='prep' AND job_id=?", (applied,)) == 1


def test_pasted_reply_and_ghost_suggestion(cfg, applied, engine):
    row = radar.paste("From: Acme Health <no-reply@greenhouse.io>\nSubject: Update\n\n"
                      "Unfortunately we will not be moving forward with your application at Acme Health.", cfg, engine)
    assert row["kind"] == "rejection" and row["proposed_outcome"] == "rejected"
    radar.dismiss(row["id"])
    db.update("jobs", applied, {"applied_at": iso_in(days=-40), "posting_closed_at": iso_in(days=-2)})
    assert radar.find_ghosts(cfg) == 1 and radar.find_ghosts(cfg) == 0
    ghost = [r for r in radar.pending() if r["kind"] == "ghost"][0]
    assert radar.confirm(ghost["id"])["outcome"] == "no_response"


def test_parse_message_reads_plain_and_html():
    raw = (b"From: Jobs <jobs@acme.example>\r\nSubject: Hello\r\nMessage-ID: <x@y>\r\n"
           b"Date: Mon, 9 Nov 2026 10:00:00 -0700\r\nContent-Type: text/html\r\n\r\n<p>We would like to <b>schedule</b> a call</p>")
    m = radar.parse_message(raw)
    assert m["msg_id"] == "<x@y>" and "schedule a call" in m["snippet"] and m["received_at"].startswith("2026-11-09")


# ---- follow-ups --------------------------------------------------------------------------

def test_follow_up_draft_sent_and_housekeeping(cfg, applied, engine):
    d = followup.draft(applied, engine, cfg)
    assert d["payload"]["nth"] == 1 and d["flags"] == []
    followup.mark_sent(applied, cfg)
    j = db.job(applied)
    assert j["follow_ups"] == 1 and j["follow_up_at"] > now_iso()
    followup.mark_sent(applied, cfg)
    assert db.job(applied)["follow_up_at"] is None          # max two follow-ups by default
    followup.snooze(applied, cfg)
    db.update("jobs", applied, {"outcome": "rejected"})
    assert followup.housekeeping(cfg)["stopped"] == 1 and db.job(applied)["follow_up_at"] is None


def test_housekeeping_queues_a_draft_when_due(cfg, applied):
    db.update("jobs", applied, {"follow_up_at": iso_in(hours=2)})
    assert followup.housekeeping(cfg)["queued"] == 1
    assert followup.housekeeping(cfg)["queued"] == 0


# ---- interviews, calendar ---------------------------------------------------------------------

def test_interview_times_calendar_and_reminder(cfg, applied):
    from zoneinfo import ZoneInfo
    start = (datetime.now(ZoneInfo("America/New_York")) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M")
    iid = interviews.add(applied, start, cfg, tz="America/New_York", kind="hiring_manager", with_whom="Sam, VP Sales")
    i = interviews.get(iid)
    assert i["starts_at"].endswith("+00:00") and db.job(applied)["outcome"] == "interview"
    assert db.scalar("SELECT COUNT(*) FROM tasks WHERE kind='prep'") == 1
    cal = interviews.ics(cfg)
    assert cal.startswith("BEGIN:VCALENDAR") and f"UID:interview-{iid}@headstart" in cal and "\r\n" in cal
    assert all(len(line.encode()) <= 75 for line in cal.split("\r\n"))
    cal_followups = "Follow up" in cal or db.job(applied)["follow_up_at"] is None
    assert cal_followups
    assert interviews.remind(cfg) == 1 and interviews.remind(cfg) == 0
    assert pushes("interview")


def test_calendar_feed_needs_its_token(cfg, applied):
    cfg["dashboard"]["password"] = "pw"
    c = TestClient(make_app(cfg))
    assert c.get("/cal/wrong.ics").status_code == 404
    r = c.get(f"/cal/{interviews.feed_token()}.ics")
    assert r.status_code == 200 and "text/calendar" in r.headers["content-type"]


# ---- prep -----------------------------------------------------------------------------------

def test_prep_task_builds_stories_and_sheet(cfg, applied, engine):
    db.enqueue("prep", applied, priority=100)
    Worker(cfg, engine=engine).drain()
    assert prep.stories() and prep.latest(applied)["payload"]["likely_questions"]
    s = prep.stories()[0]
    edited = prep.edit_story(s["id"], {"result": "Cut 90 percent of tickets."}, cfg)
    assert edited["edited"] == 1 and any("90" in f for f in edited["flags"])


def test_mock_turn_and_thanks(cfg, applied, engine):
    r = prep.mock_turn(applied, "discovery", [], engine, cfg)
    assert r["next_question"] and not r["done"]
    with pytest.raises(ValueError):
        prep.mock_turn(applied, "discovery", [{"q": "Hi", "a": ""}], engine, cfg)
    with pytest.raises(ValueError):
        prep.mock_turn(applied, "nonsense", [], engine, cfg)
    iid = interviews.add(applied, "2026-12-01T10:00", cfg)
    d = prep.thanks(iid, engine, cfg)
    assert d["payload"]["body"] and d["flags"] == []


# ---- company intel ------------------------------------------------------------------------------

def test_dns_signals():
    sig = intel.dns_signals({"mx": ["1 aspmx.l.google.com."], "txt": ["v=spf1 include:_spf.google.com ~all",
                                                                      "slack-domain-verification=abc",
                                                                      "zoom_verify_abc", "apple-domain-verification=x",
                                                                      "ms=ms123"]})
    by = {(s["category"], s["value"]): s for s in sig}
    assert by[("email", "Google Workspace")]["strength"] == "strong"
    assert ("chat", "Slack") in by and ("meetings", "Zoom") in by and ("laptops", "Mac") in by
    assert by[("email", "Microsoft 365")]["strength"] == "weak"
    assert intel.dns_signals({"mx": ["0 acme-com.mail.protection.outlook.com."], "txt": []})[0]["value"] == "Microsoft 365"


def test_card_ranks_evidence_and_marks_preferences(cfg, applied, engine):
    c = intel.card("Acme Health", cfg)
    assert c["tools"]["chat"]["best"]["value"] == "Slack" and c["tools"]["chat"]["best"]["source"] == "postings"
    assert c["tools"]["meetings"]["best"]["value"] == "Google Meet"
    intel.add_fact("Acme Health", "chat", "Microsoft Teams", "told in the interview")
    c = intel.card("Acme Health", cfg)
    assert c["tools"]["chat"]["best"]["source"] == "you" and c["tools"]["chat"]["matches_pref"]
    intel.recall("Acme Health", engine, cfg)
    assert intel.card("Acme Health", cfg)["sector"] == "healthtech"
    intel.add_fact("Example Devices", "laptops", "Mac", "they only provide Macs")   # a fact the person told us
    assert intel.card("Example Devices", cfg)["tools"]["laptops"]["best"]["value"] == "Mac"
    assert "AI recall" in intel.summary_text(intel.card("Acme Health", cfg))


def test_glassdoor_paste_merges(cfg, engine):
    with pytest.raises(ValueError):
        intel.parse_glassdoor("Acme", "too short", engine, cfg)
    g = intel.parse_glassdoor("Acme", "x" * 200, engine, cfg)
    g = intel.parse_glassdoor("Acme", "y" * 200, engine, cfg)
    assert g["overall_rating"] == 4.1 and len(g["salaries"]) == 1 and g["pasted_at"]


# ---- analytics ------------------------------------------------------------------------------------

def _applied_job(cfg, i, score, outcome, minutes_after):
    t = datetime.now() - timedelta(days=10)
    jid = db.insert("jobs", {"uid": f"t{i}", "source": "greenhouse", "board": "b", "company": f"Co{i}",
                             "title": "Solutions Engineer", "first_seen_at": t.isoformat(), "fresh_at": t.isoformat(),
                             "status": "applied", "fit_score": score, "outcome": outcome,
                             "applied_at": (t + timedelta(minutes=minutes_after)).isoformat()})
    return jid


def test_report_and_threshold_suggestion(cfg):
    for i in range(8):
        _applied_job(cfg, i, 55, "interview" if i < 4 else None, 60)
    for i in range(8, 16):
        _applied_job(cfg, i, 72, "screen" if i < 10 else "rejected", 3000)
    rep = analytics.report(cfg)
    assert rep["n"] == 16 and rep["responses"] == 6
    speed = {r["label"]: r for r in rep["speed"]}
    assert speed["under 2 hours"]["rate"] == 50 and speed["1 to 3 days"]["rate"] == 25
    s = rep["suggestions"]
    assert s and s[0]["setting"] == "ai.auto_draft_min_fit" and s[0]["value"] == 50
    analytics.accept(cfg, "ai.auto_draft_min_fit", 50)
    assert cfg["ai"]["auto_draft_min_fit"] == 50 and db.kv_get("cfg_overrides")["ai.auto_draft_min_fit"] == 50
    assert analytics.weekly(cfg) is False          # no ntfy topic in tests: recorded, not delivered
    assert pushes("weekly")


# ---- variants, ATS, answers --------------------------------------------------------------------------

def test_variant_block_flags_and_diff(cfg, profile):
    (cfg.path("variants")).write_text(yaml.safe_dump({"variants": {"healthtech": {
        "sectors": ["healthtech"], "lead_with": ["hosp-audit"], "pin": ["hosp-rfp"], "ban": ["race-budget"]}}}))
    block = variants.prompt_block("healthtech", variants.load_variants(cfg)["healthtech"], profile) \
        if hasattr(variants, "load_variants") else variants.prompt_block("healthtech", {"lead_with": ["hosp-audit"]}, profile)
    assert "hosp-audit" in block
    packet = {"resume": {"experiences": [{"id": "race", "bullets": [{"text": "x", "source_ids": ["race-budget"]}]}]}}
    f = variants.flags(packet, {"ban": ["race-budget"], "pin": ["hosp-rfp"]})
    assert len(f) == 2 and all(x["level"] == "warn" for x in f)
    a = {"resume": {"headline": "One", "experiences": []}, "letter": {"paragraphs": [{"text": "Same"}]}}
    b = {"resume": {"headline": "Two", "experiences": []}, "letter": {"paragraphs": [{"text": "Same"}]}}
    ops_ = [l["op"] for l in variants.diff(a, b, profile)]
    assert ops_.count("add") == 1 and ops_.count("del") == 1 and "same" in ops_


def test_draft_uses_variant_for_sector(cfg, engine, profile):
    save_companies(cfg, [{"name": "Acme Health", "sector": "healthtech"}])
    (cfg.path("variants")).write_text(yaml.safe_dump({"variants": {"healthtech": {"sectors": ["healthtech"],
                                                                                  "lead_with": ["hosp-audit"]}}}))
    job_id = pipeline.add_manual(cfg, "https://example.com/v", "Acme Health", "Solutions Engineer", "Remote", DESC)
    Worker(cfg, engine=engine).drain()
    assert db.latest_packet(job_id)["variant"] == "healthtech"
    assert any("<variant>" in p for purpose, p in engine.calls if purpose == "draft")


def test_ats_check_on_rendered_packet(cfg, applied):
    p = db.latest_packet(applied)
    ats = p.get("ats") or atscheck.check(p["id"], cfg)
    names = {c["name"]: c for c in ats["checks"]}
    assert names["Name, email and phone are readable"]["ok"]
    assert names["Every employer and job title is readable"]["ok"]
    assert ats["passed"] >= ats["total"] - 2


def test_answer_library(cfg, applied):
    assert answerlib.add("Why do you want to work at Acme?", "Because the integration work is the job I do now.", applied, "Acme")
    assert answerlib.add("Why do you want to work at Acme?", "Because the integration work is the job I do now.") is None
    hits = answerlib.similar("Why do you want to work here at Beta?")
    assert hits and hits[0]["company"] == "Acme"
    assert "earlier_answers" in answerlib.prompt_block([{"label": "Why do you want to work for us?"}])
    assert "## Why do you want" in answerlib.markdown()


# ---- discovery, areas, pay ------------------------------------------------------------------------------

def test_discovery_suggestions_and_tiers(cfg):
    save_companies(cfg, [{"name": "Kaltura", "domain": "kaltura.com", "source": "greenhouse", "board": "k", "tier": "normal"}])
    n = discovery.from_seed(cfg)
    assert n > 20 and not db.scalar("SELECT id FROM suggestions WHERE company='Kaltura'")
    assert discovery.from_seed(cfg) == 0
    db.insert("boards", {"key": "greenhouse:k", "company": "Kaltura", "source": "greenhouse", "board": "k",
                         "tier": "normal", "baseline_done": 1})
    for i in range(3):
        db.insert("jobs", {"uid": f"k{i}", "source": "greenhouse", "board": "k", "company": "Kaltura", "title": "SE",
                           "tier": "core", "first_seen_at": now_iso(), "status": "new"})
        db.insert("jobs", {"uid": f"f{i}", "source": "greenhouse", "board": "k", "company": "Kaltura", "title": "SE",
                           "tier": "core", "first_seen_at": now_iso(), "status": "filtered"})
    db.x("UPDATE jobs SET status='filtered' WHERE uid LIKE 'k%'")
    assert discovery.tune_tiers(cfg) == []          # SE roles in other places do not count
    db.x("UPDATE jobs SET status='new' WHERE uid LIKE 'k%'")
    ch = discovery.tune_tiers(cfg)
    assert ch and ch[0]["to"] == "hot" and discovery.load_companies(cfg)[0]["tier"] == "hot"


def test_area_fit_and_cost_adjustment(cfg):
    cfg.path("areas").write_text(yaml.safe_dump({"home": "Denver area", "criteria": [{"id": "x", "label": "X", "weight": 2}],
                                                 "areas": {"Denver area": {"cost_index": 95, "scores": {"x": 4}},
                                                           "Research Triangle": {"cost_index": 105, "office_days_max": 2,
                                                                           "scores": {"x": None}}}}))
    job = {"area": "Research Triangle", "comp_min": 100000, "comp_max": 140000,
           "description": "Hybrid: 3 days a week in office in Raleigh."}
    f = areas.job_fit(job, cfg)
    assert f["office_days"] == 3 and f["office_ok"] is False
    assert f["adjusted"]["max"] == int(140000 * 95 / 105)
    rows = {r["name"]: r for r in areas.comparison(cfg)}
    assert rows["Denver area"]["criteria_total"] == 8 and rows["Research Triangle"]["criteria_total"] is None


def test_pay_kind_market_offers_and_brief(cfg, engine):
    assert pay.pay_kind({"comp_max": 150000, "description": "OTE $150k with a 70/30 split"}) == \
        {"kind": "ote", "split": "70/30", "variable": True}
    assert pay.pay_kind({"comp_max": 120000, "description": "Base salary range"})["kind"] == "base"
    for i in range(4):
        db.insert("jobs", {"uid": f"p{i}", "source": "lever", "board": "b", "company": "C", "title": "Solutions Engineer",
                           "tier": "core", "comp_min": 100000 + i * 10000, "comp_max": 130000 + i * 10000,
                           "first_seen_at": now_iso(), "status": "filtered", "remote": 1})
    m = pay.market(cfg)
    assert m["n"] == 4 and any(r["where"] == "Remote (US)" and r["n"] == 4 for r in m["rows"])
    oid = pay.save_offer({"company": "Acme", "base": "120k", "variable": "30,000", "signing": "5000"})
    o = pay.compare(cfg)[0]
    assert o["base"] == 120000 and o["ongoing"] == 150000 and o["first_year"] == 155000 and o["variable_share"] == 20
    d = pay.negotiate(oid, engine, cfg)
    assert d["payload"]["offer_id"] == oid and pay.latest_brief(oid)["id"] == d["id"]


# ---- Today, learning, portfolio --------------------------------------------------------------------------

def test_today_urgency_and_goal(cfg, applied):
    fresh = {"fit_score": 60, "fresh_at": iso_in(minutes=-30)}
    old = {"fit_score": 80, "fresh_at": iso_in(days=-3)}
    assert today.urgency(fresh, cfg) > today.urgency(old, cfg)
    g = today.goal_state(cfg)
    assert g["goal"] == 2 and g["week"] >= 1
    q = today.queue(cfg)
    assert "ready" in q and "followups" in q


def test_learning_plan_and_trend(cfg, engine):
    db.x("INSERT INTO gap_reviews (key, term, status, updated_at) VALUES ('salesforce', 'Salesforce', 'cant', ?)", (now_iso(),))
    assert learning.candidates()[0]["term"] == "Salesforce"
    lid = learning.plan("Salesforce", engine, cfg)
    assert learning.candidates() == []
    it = learning.update(lid, status="done")
    assert it["progress"] == 100 and it["done_at"]
    learning.snapshot()
    learning.snapshot()
    assert len(learning.trend()) == 1


def test_portfolio_case_and_site(cfg, engine):
    with pytest.raises(ValueError):
        portfolio.generate(["nope"], "", engine, cfg)
    cid = portfolio.generate(["hosp-audit"], "", engine, cfg)
    portfolio.edit(cid, "<script>x</script>", {"outcome": "Fine."}, cfg)
    html = portfolio.site_html(cfg)
    assert "&lt;script&gt;" in html and "<script>x" not in html and "Pat Example" in html
    portfolio.tick("record", True)
    assert portfolio.checklist() == {"record": True}
    assert portfolio.export(cfg).endswith("index.html")


# ---- ops and security -------------------------------------------------------------------------------------

def test_backup_and_restore_roundtrip(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(type(cfg), "root", property(lambda self: tmp_path))
    db.kv_set("marker", "before")
    path = ops.backup(cfg)
    assert path.exists() and oct(path.stat().st_mode & 0o777) == "0o600"
    db.kv_set("marker", "after")
    db.conn().close()
    db._local.conn = None
    done = ops.restore(path, cfg)
    db.init(cfg.db_path)
    assert "database" in done and db.kv_get("marker") == "before"
    assert ops.list_backups(cfg)


def test_watchdog_pushes_once_when_stale(cfg):
    ops.heartbeat(cfg)
    assert ops.watchdog(cfg) == "ok"
    hb = ops.heartbeat_file(cfg)
    hb.write_text(json.dumps({"ts": time.time() - 3600}))
    assert ops.watchdog(cfg).startswith("stale for")
    assert ops.watchdog(cfg) == "stale, already alerted"
    ops.heartbeat(cfg)
    assert ops.watchdog(cfg) == "recovered"


def test_log_rotation(cfg):
    cfg["ops"]["log_max_mb"] = 0.001
    (cfg.data_dir / "headstart.log").write_bytes(b"x" * 5000)
    assert ops.rotate_logs(cfg) and (cfg.data_dir / "headstart.log").stat().st_size == 0


def test_totp_matches_rfc_6238():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert security.totp(secret, at=59) == "287082"
    assert security.totp(secret, at=1111111109) == "081804"
    assert security.verify(secret, "287 082", at=59) and not security.verify(secret, "287083", at=59)


def test_network_gate_and_totp_login(cfg):
    assert security.ip_allowed("100.101.1.2", ["100.64.0.0/10"]) and not security.ip_allowed("8.8.8.8", ["10.0.0.0/8"])
    cfg["dashboard"]["allowed_networks"] = ["10.0.0.0/8"]
    c = TestClient(make_app(cfg), client=("8.8.8.8", 5000))
    assert c.get("/health").status_code == 403
    cfg["dashboard"]["allowed_networks"] = []
    cfg["dashboard"].update(password="pw", totp_secret=security.new_secret())
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.post("/login", data={"password": "pw", "code": "000000"}).status_code == 401
    r = c.post("/login", data={"password": "pw", "code": security.totp(cfg["dashboard"]["totp_secret"])})
    assert r.status_code == 303 and c.get("/today").status_code == 200


def test_session_idle_expiry(cfg):
    cfg["dashboard"]["password"] = "pw"
    c = TestClient(make_app(cfg), follow_redirects=False)
    c.post("/login", data={"password": "pw"})
    k = db.q1("SELECT k FROM kv WHERE k LIKE 'session:%'")["k"]
    s = db.kv_get(k)
    db.kv_set(k, {**s, "seen": iso_in(days=-20)})
    assert c.get("/today").status_code == 303


# ---- the periodic loop and every page ------------------------------------------------------------------------

def test_periodic_tick_runs_clean(cfg, applied, engine):
    ran = periodic.tick(cfg, engine)
    assert {"reminders", "followups", "intel", "ghosts", "tiers", "gap_trend"} <= set(ran)
    assert periodic.tick(cfg, engine) == ["reminders"]


def test_every_new_page_renders(cfg, applied, engine):
    iid = interviews.add(applied, "2026-12-01T10:00", cfg)
    db.enqueue("prep", applied, priority=100)
    Worker(cfg, engine=engine).drain()
    oid = pay.save_offer({"company": "Acme", "base": "120000", "job_id": str(applied)})
    pay.negotiate(oid, engine, cfg)
    prep.thanks(iid, engine, cfg)
    followup.draft(applied, engine, cfg)
    radar.paste("From: x@acme.example\nSubject: Acme Health\n\nWe would like to schedule an interview.", cfg, engine)
    portfolio.generate(["hosp-audit"], "", engine, cfg)
    learning.add_cert("AWS Certified Cloud Practitioner")
    discovery.from_seed(cfg)
    answerlib.add("Why us?", "Because of the integrations work, which is most of what I do now.", applied, "Acme")
    intel.parse_glassdoor("Acme Health", "x" * 200, engine, cfg)
    db.enqueue("draft", applied, priority=1)
    Worker(cfg, engine=engine).drain()
    c = TestClient(make_app(cfg))
    key = intel.key("Acme Health")
    for path in ("/today", "/today/review", "/more", "/replies", "/interviews", f"/job/{applied}/prep", "/stories",
                 "/companies", f"/company/{key}", "/answers", "/answers/export.md", "/areas", "/pay", f"/pay/offer/{oid}",
                 "/learn", "/portfolio", "/portfolio/preview", "/system", f"/job/{applied}", f"/job/{applied}/apply",
                 f"/job/{applied}/diff", "/insights", "/sources", "/", "/pipeline", "/gaps", "/careers"):
        r = c.get(path)
        assert r.status_code == 200, (path, r.text[:300])
    assert "Slack" in c.get(f"/company/{key}").text
    assert "use it in this packet only" not in c.get("/today").text


def test_new_forms_post(cfg, applied, engine):
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert c.post(f"/job/{applied}/interviews", data={"starts": "2026-12-02T09:30", "tz": "America/Chicago",
                                                     "kind": "technical"}).status_code == 303
    iid = interviews.for_job(applied)[0]["id"]
    assert c.post(f"/interviews/{iid}/debrief", data={"debrief": "Went well", "asked": "Q1\nQ2", "rating": "4"}).status_code == 303
    assert interviews.get(iid)["asked"] == ["Q1", "Q2"]
    for action in ("sent", "snooze"):
        assert c.post(f"/job/{applied}/followup/{action}").status_code == 303
    assert c.post(f"/company/{intel.key('Acme Health')}/fact", data={"category": "laptops", "value": "Mac"}).status_code == 303
    assert c.post("/pay/offer", data={"company": "Beta", "base": "112000"}).status_code == 303
    assert c.post("/learn/cert", data={"name": "Cert"}).status_code == 303
    assert c.post("/portfolio/tick", data={"item": "pick", "done": "1"}).json() == {"ok": True}
    assert c.post(f"/job/{applied}/mock", json={"mode": "recruiter", "thread": []}).json()["next_question"]
    r = c.post("/insights/accept", data={"setting": "ai.not_allowed", "value": "1"})
    assert r.status_code == 400


# ---- themes ---------------------------------------------------------------------------------------------

def test_theme_setting_applies_to_every_page(cfg, applied):
    from headstart.web.more import THEMES
    c = TestClient(make_app(cfg))
    assert 'data-theme="glass"' in c.get("/today").text          # default
    pages = ("/today", "/", "/pipeline", "/gaps", "/insights", "/more", "/settings", f"/job/{applied}",
             f"/job/{applied}/apply", f"/job/{applied}/prep", "/sources", "/system", "/login")
    for t in THEMES:
        r = c.post("/settings/ui", data={"theme": t["key"], "toggles": "1", "art": "1", "motion": "1"},
                   headers={"Accept": "application/json"})
        assert r.json()["theme"] == t["key"]
        for path in pages:
            html = c.get(path).text
            assert f'data-theme="{t["key"]}"' in html, (t["key"], path)
            assert ('class="bgart"' in html) == (t["key"] != "classic"), (t["key"], path)
    c.post("/settings/ui", data={"theme": "wabi", "toggles": "1"}, headers={"Accept": "application/json"})
    assert 'class="bgart"' not in c.get("/today").text            # art switched off
    assert c.post("/settings/ui", data={"theme": "nope"}, headers={"Accept": "application/json"}).json()["theme"] == "wabi"


# ---- layouts: icons, tabs and lanes ------------------------------------------------------------------------

def test_layouts_use_tabs_lanes_and_icons(cfg, applied):
    c = TestClient(make_app(cfg))
    more = c.get("/more").text
    assert more.count('class="lt"') >= 14 and more.count('<svg class="ico') >= 14       # launcher tiles with icons
    nav = c.get("/today").text
    assert nav.count('<svg class="ico') >= 11                                          # icons in both navs
    for path, tabs in (("/today", ["act", "soon", "leads"]), ("/", ["ready", "submit", "working", "scored"]),
                       (f"/job/{applied}", ["overview", "packet", "track", "posting", "history"]),
                       ("/insights", ["outcomes", "funnel", "gaps", "ai"]), (f"/job/{applied}/prep", ["interviews", "sheet", "practice"]),
                       ("/sources", ["add", "watch", "suggestions", "boards"]), ("/system", ["running", "security", "backups"]),
                       ("/pay", ["market", "offers"]), ("/interviews", ["soon", "calendar"]), ("/pipeline", ["new", "ready", "applied"])):
        html = c.get(path).text
        for t in tabs:
            assert f'data-tab="{t}"' in html and f'data-pane="{t}"' in html, (path, t)
    assert 'class="tabset lanes' in c.get("/").text and 'class="tabset lanes board5"' in c.get("/pipeline").text
    assert 'data-pane' not in c.get("/pipeline?view=list").text
    assert 'id="followup"' in c.get(f"/job/{applied}").text        # old #followup links still land inside the Track tab


# ---- equity --------------------------------------------------------------------------------------------------

def _profile(forms, tickers=()):
    return {"tickers": list(tickers), "forms": [{"form": f, "date": d, "acc": "x"} for f, d in forms]}


def test_sec_signals_read_stage_from_filings():
    from headstart import equity
    today = datetime.now().date()
    d = lambda days: (today - timedelta(days=days)).isoformat()
    assert equity.sec_signals(_profile([("10-Q", d(40)), ("10-K", d(200))], ["ZM"]))["stage"] == "public"
    assert equity.sec_signals(_profile([("10-Q", d(40)), ("424B4", d(300))], ["NEW"]))["stage"] == "recent_ipo"
    assert equity.sec_signals(_profile([("S-1", d(60)), ("D", d(900))]))["stage"] == "ipo_filed"
    assert equity.sec_signals(_profile([("25-NSE", d(100)), ("10-Q", d(150)), ("DEFM14A", d(200))], ["OLD"]))["stage"] == "acquired"
    s = equity.sec_signals(_profile([("D", d(400)), ("D", d(1200))]))
    assert s["stage"] is None and len(s["form_d"]) == 2 and "Form D" in s["why"]


def test_assess_combines_sec_funding_and_notes(cfg, engine):
    from headstart import equity
    equity.save_funding("Acme Health", equity.recall_funding("Acme Health", engine, cfg))
    a = equity.assess("Acme Health", cfg)
    assert a["stage"] == "late" and a["liquidity_5y"] == [0.30, 0.50]   # $2B valuation counts as late stage; a range, never one figure
    assert any("2021" in n for n in a["notes"]) and any(e["source"] == "ai" for e in a["evidence"])
    pasted = equity.recall_funding("Acme Health", engine, cfg, pasted="Acme raised a Series E ... " * 5)
    equity.save_funding("Acme Health", pasted)
    assert equity.assess("Acme Health", cfg)["funding"]["source"] == "pasted"


def test_rsu_and_option_scenarios(cfg):
    from headstart import equity
    r = equity.rsu_scenarios(120000, 50, cfg)
    y1, y4 = r["rows"][0], r["rows"][3]
    assert y1["flat"] == 30000 and y4["flat"] == 120000           # one-year cliff, then a quarter a year
    assert y4["low"] < y4["mid"] < y4["high"]
    assert equity.rsu_scenarios(120000, 50, cfg, refresh_per_year=20000)["rows"][3]["flat"] > 120000
    o = equity.option_scenarios(20000, 4.0, 12.0, "late", cfg)
    assert o["rows"][0]["vested"] == 5000 and o["rows"][3]["vested"] == 20000
    assert o["rows"][3]["low"] <= o["rows"][3]["mid"] <= o["rows"][3]["high"]
    assert o["need_price"] == 79.0 and o["need_multiple"] > 8      # $1.5M / 20k options + $4 strike
    under = equity.option_scenarios(10000, 20.0, 10.0, "early", cfg)
    assert under["rows"][3]["low"] == 0                           # underwater options are worth nothing, not negative
    n = equity.needed_public(1_500_000, 150000, 50)
    assert n["multiple"] == 10.0
    ch = equity.fan_chart(r["rows"])
    assert ch["band"] and ch["mid"] and len(ch["years"]) == 5


def test_equity_pages_render(cfg, applied, engine, monkeypatch):
    from headstart import equity
    monkeypatch.setattr(equity, "find_entity", lambda company, cfg: None)
    equity.save_funding("Acme Health", equity.recall_funding("Acme Health", engine, cfg))
    c = TestClient(make_app(cfg))
    key = intel.key("Acme Health")
    page = c.get(f"/company/{key}").text
    assert 'data-pane="equity"' in page and "Late stage" in page and "pre-IPO" not in page and "not financial advice" in page
    calc = c.get(f"/company/{key}?kind=options&shares=20000&strike=4&price=12").text
    assert "needs an exit at about" in calc and "$79.00" in calc
    assert "Late stage or IPO filed" in c.get("/companies").text
    oid = pay.save_offer({"company": "Acme Health", "base": "120000", "eq_type": "options", "eq_shares": "20000",
                          "eq_strike": "4", "eq_price": "12", "job_id": str(applied)})
    o = db.q1("SELECT * FROM offers WHERE id=?", (oid,))
    assert o["eq_shares"] == 20000 and o["eq_strike"] == 4.0 and o["eq_type"] == "options"
    assert "needs an exit at about" in c.get(f"/pay/offer/{oid}").text
    db.enqueue("equity", applied, payload={"company": "Acme Health"})
    Worker(cfg, engine=engine).drain()
    assert db.q1("SELECT sec_at FROM company_intel WHERE key=?", (key,))["sec_at"]


# ---- Ask Claude ------------------------------------------------------------------------------------------------

def test_ask_about_a_job_drafts_checked_answers(cfg, applied, engine):
    from headstart import ask
    c = TestClient(make_app(cfg, worker=Worker(cfg, engine=engine)))
    page = c.get(f"/job/{applied}").text
    assert 'data-pane="ask"' in page and "Why did you decide to apply to this role at Acme Health?" in page
    r = c.post("/ask/send", json={"job_id": applied, "question": "Why did you decide to apply to this role at Acme Health?"}).json()
    t = r["turn"]
    assert t["kind"] == "draft" and t["a"] and t["source_ids"] and t["flags"] == [] and t["questions_for_you"]
    prompt = [p for purpose, p in engine.calls if purpose == "ask"][-1]
    assert "<posting>" in prompt and "Acme Health" in prompt and "<career_bank>" in prompt
    r2 = c.post("/ask/send", json={"job_id": applied, "chat_id": r["chat_id"], "question": "What should I ask them?"}).json()
    assert r2["chat_id"] == r["chat_id"] and r2["index"] == 1
    assert "Candidate: Why did you decide" in [p for purpose, p in engine.calls if purpose == "ask"][-1]
    assert c.post(f"/ask/{r['chat_id']}/save", data={"index": "0"}).json()["saved"] is True
    assert answerlib.similar("Why did you decide to apply to this role?")
    assert "Save to answer library" in c.get(f"/job/{applied}").text          # the thread survives a reload
    bad = c.post("/ask/send", json={"job_id": applied, "chat_id": r["chat_id"], "question": "  "})
    assert bad.status_code == 400


def test_ask_flags_invented_numbers_in_drafts(cfg, applied):
    from headstart import ask
    eng = MockEngine(cfg, responses={"ask": {"kind": "draft", "answer": "I audited 900 integrations as a Solutions Engineer.",
                                             "source_ids": ["hosp-audit"], "questions_for_you": [], "suggestions": []}})
    cid = ask.create(applied)
    t = ask.turn(cid, "Write my answer", eng, cfg)
    assert any("900" in f for f in t["flags"]) and any("job title" in f for f in t["flags"])


def test_general_ask_page(cfg, applied, engine):
    c = TestClient(make_app(cfg, worker=Worker(cfg, engine=engine)))
    assert c.get("/ask").status_code == 200 and "Ask AI" in c.get("/more").text
    r = c.post("/ask/send", json={"question": "Which roles should I focus on this week?"}).json()
    assert r["turn"]["kind"] in ("info", "advice")
    assert "<pipeline>" in [p for purpose, p in engine.calls if purpose == "ask"][-1]
    assert "Which roles should I focus" in c.get(f"/ask?c={r['chat_id']}").text
    assert c.post(f"/ask/{r['chat_id']}/delete", follow_redirects=False).status_code == 303
