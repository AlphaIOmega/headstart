"""Truth checks: the rules that need no model."""
import copy

from headstart import db, truth
from headstart.truth import deterministic_flags, numbers

JOB = {"id": 1, "company": "Acme", "title": "Solutions Engineer",
       "description": "You will demo on Salesforce and Kubernetes. Experience with Gainsight is a plus."}


def packet(**over):
    p = {
        "resume": {
            "headline": "Clinical systems · REST APIs · Vendor evaluations",
            "summary": {"text": "5+ years administering enterprise SaaS for a 12,000-employee health network.",
                        "source_ids": ["pos-years"]},
            "competencies": ["sk-okta", "sk-python"],
            "experiences": [{"id": "hosp", "bullets": [
                {"text": "Checked roughly 40 SSO integrations using Python and the Okta REST API.",
                 "source_ids": ["hosp-audit"]}]}],
        },
        "letter": {"paragraphs": [{"text": "I have bought and rolled out enterprise software.",
                                   "source_ids": ["pos-customer"]}]},
    }
    p = copy.deepcopy(p)
    for k, v in over.items():
        section, field = k.split("__")
        p[section][field] = v
    return p


def kinds(flags, level="block"):
    return {f["kind"] for f in flags if f["level"] == level}


def test_numbers():
    assert numbers("$60K budget, 900+ runners, 12,000 staff, HL7 2.5") == {60000.0, 900.0, 12000.0, 2.5}


def test_clean_packet_passes(profile):
    assert deterministic_flags(packet(), profile, JOB) == []


def test_invented_number_is_blocked(profile):
    p = packet(resume__experiences=[{"id": "hosp", "bullets": [
        {"text": "Audited 500 SSO integrations, cutting risk by 30%.", "source_ids": ["hosp-audit"]}]}])
    flags = deterministic_flags(p, profile, JOB)
    assert "number" in kinds(flags)
    assert any("500" in f["message"] for f in flags) and any("30" in f["message"] for f in flags)


def test_number_must_come_from_the_cited_entry(profile):
    # 300 is in the bank, but not in the entry this bullet cites
    p = packet(resume__experiences=[{"id": "hosp", "bullets": [
        {"text": "Led discovery for 300 departments.", "source_ids": ["hosp-discovery"]}]}])
    assert "number" in kinds(deterministic_flags(p, profile, JOB))


def test_invented_skill_is_blocked(profile):
    flags = deterministic_flags(packet(resume__competencies=["sk-okta", "sk-kubernetes"]), profile, JOB)
    assert "skill" in kinds(flags)


def test_unknown_source_is_blocked(profile):
    p = packet(resume__summary={"text": "Experienced with platforms.", "source_ids": ["made-up"]})
    assert "source" in kinds(deterministic_flags(p, profile, JOB))


def test_tool_borrowed_from_posting_is_blocked_in_resume(profile):
    p = packet(resume__experiences=[{"id": "hosp", "bullets": [
        {"text": "Built demos in Salesforce for department leaders.", "source_ids": ["hosp-discovery"]}]}])
    flags = deterministic_flags(p, profile, JOB)
    assert "borrowed" in kinds(flags)
    assert any("Salesforce" in f["message"] for f in flags)


def test_borrowed_term_in_letter_is_only_a_warning(profile):
    p = packet(letter__paragraphs=[{"text": "I have not used Gainsight, and would learn it quickly.",
                                    "source_ids": ["pos-customer"]}])
    flags = deterministic_flags(p, profile, JOB)
    assert "borrowed" in kinds(flags, "warn") and "borrowed" not in kinds(flags, "block")


def test_implied_title_is_blocked(profile):
    p = packet(letter__paragraphs=[{"text": "In my years as a Solutions Engineer I ran many demos.",
                                    "source_ids": ["pos-customer"]}])
    assert "title" in kinds(deterministic_flags(p, profile, JOB))


def test_never_phrase_is_blocked(profile):
    p = packet(letter__paragraphs=[{"text": "I exceeded quota every year.", "source_ids": ["pos-customer"]}])
    assert "never_claim" in kinds(deterministic_flags(p, profile, JOB))


def test_editing_or_confirming_clears_a_flag(cfg):
    job_id = db.insert("jobs", {"uid": "t:1", "source": "manual", "company": "Acme", "title": "SE",
                                "first_seen_at": "2026-01-01T00:00:00+00:00", "status": "new"})
    pid = db.insert("packets", {"job_id": job_id, "version": 1, "created_at": "x", "truth": {"flags": [
        {"key": "summary", "level": "block", "kind": "number", "message": "m", "resolved": None},
        {"key": "letter:0", "level": "block", "kind": "unsupported", "message": "m", "resolved": None}]}})
    assert len(truth.blocking(db.packet(pid)["truth"])) == 2
    truth.resolve(pid, "summary", "edited")
    truth.resolve(pid, "letter:0", "confirmed")
    assert truth.blocking(db.packet(pid)["truth"]) == []
