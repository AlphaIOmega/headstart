"""A sample role, packet and application to look at before connecting anything (WP1 / E).

Built in memory from fixed data every time: nothing is written to the database or settings, nothing is sent to a
phone, and no AI is asked. Every screen that shows it says "Sample".
"""
from __future__ import annotations

from . import explain

PROFILE = {
    "identity": {"name": "Sam Sample", "email": "sam@example.com", "location": "Denver, CO"},
    "experiences": [{"id": "ops", "employer": "Mountain Clinics", "title": "Systems Analyst", "start": "2022-01", "end": None,
                     "bullets": [{"id": "ops-sso", "text": "Moved 40 clinic apps to single sign-on with Okta over six months."},
                                 {"id": "ops-req", "text": "Ran requirements interviews with clinic managers for new software."}]}],
    "skills": [{"id": "sk-okta", "name": "Okta"}, {"id": "sk-sql", "name": "SQL"}],
}

JOB = {
    "id": 0, "title": "Solutions Engineer", "company": "Acme Health Software", "location": "Remote - US",
    "comp": "", "comp_max": None, "fit_score": 74, "status": "ready",
    "description": ("You will run technical discovery with hospital IT teams and lead product demonstrations. "
                    "Experience with single sign-on and identity platforms such as Okta is required. "
                    "2+ years in a customer-facing pre-sales role is required. "
                    "Some travel to customer sites, up to 20%."),
    "fit": {"score": 74, "one_line": "Discovery and SSO line up; no pre-sales title yet",
            "must_haves": [
                {"item": "Experience with single sign-on and identity platforms such as Okta", "verdict": "met",
                 "evidence_ids": ["ops-sso"], "note": ""},
                {"item": "Run technical discovery with IT teams", "verdict": "met", "evidence_ids": ["ops-req"], "note": ""},
                {"item": "2+ years in a customer-facing pre-sales role", "verdict": "partial", "evidence_ids": [],
                 "note": "Customer-facing work, not in a sales team"}],
            "red_flags": ["Travel up to 20%"], "location": {"verdict": "yes", "note": "Remote in the US"}},
}


def sample() -> dict:
    return {
        "job": JOB,
        "why": explain.explain(JOB, PROFILE),
        "lines": [
            {"text": "Moved 40 clinic apps to single sign-on with Okta over six months.", "state": "supported",
             "source": "Your career bank: Moved 40 clinic apps to single sign-on with Okta over six months."},
            {"text": "Led customer-facing technical discovery for enterprise software purchases.", "state": "supported",
             "source": "Your career bank: Ran requirements interviews with clinic managers for new software."},
            {"text": "Exceeded a $1.2M sales quota in 2024.", "state": "disputed",
             "source": "Nothing in your career bank mentions a quota or sales figures.",
             "options": ["Edit line", "Remove line", "Confirm for this application"]},
        ],
        "apply": {"version": 2, "destination": "boards.greenhouse.io (a Greenhouse form)",
                  "fills": ["Name, email, phone, location", "Your approved answers to the form's questions"],
                  "leaves": ["Consent boxes and legal statements", "Demographic questions", "Pressing Submit"]},
        "timeline": [("Dec 2", "Found and scored (fit 74)"), ("Dec 2", "Packet v1 drafted and fact-checked: 1 line to check"),
                     ("Dec 3", "You removed the quota line; version 2 approved"), ("Dec 3", "You confirmed you submitted"),
                     ("Dec 9", "Reply confirmed by you: phone screen"), ("Dec 12", "Interview with the hiring manager")],
    }
