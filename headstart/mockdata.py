"""Canned model responses for the mock engine (tests and `headstart demo`).

They are built from the real career bank, quoting its bullets verbatim, so a mock
packet passes the truth checks the same way a careful real draft would.
"""
from __future__ import annotations

from . import bank
from .config import load_profile


def respond(purpose: str, prompt: str, cfg) -> dict:
    profile = load_profile(cfg) if cfg is not None else {}
    if purpose == "import" and "<answers>" in prompt:          # Setup: applying answers to open questions
        import json
        import re
        m = re.search(r"<career_bank>\n(.*)\n</career_bank>", prompt, re.S)
        try:
            bank = json.loads(m.group(1)) if m else {}
        except ValueError:
            bank = {}
        bank["open_questions"] = []
        return {"bank": bank, "changes": ["(demo) Your answers were noted; no line needed changing."]}
    if purpose == "health":
        return {"ok": True}
    if purpose == "score":
        return score(profile)
    if purpose == "draft":
        return draft(profile)
    if purpose == "verify":
        import re
        return {"items": [{"key": k, "verdict": "supported", "note": ""}
                          for k in re.findall(r"^key: (\S+)$", prompt, re.M)]}
    if purpose == "answer":
        import re
        return {"answers": [{"id": i, "answer": "", "source_ids": [], "needs_user": True,
                             "note": "mock engine does not draft answers"}
                            for i in re.findall(r'"id": "([^"]+)"', prompt)]}
    if purpose == "gap":
        return gap(prompt)
    return extra(purpose, prompt, profile)


def _first_bullet(profile: dict) -> dict:
    for e in bank.experiences(profile):
        for b in e.get("bullets") or []:
            return b
    return {"id": "", "text": ""}


def extra(purpose: str, prompt: str, profile: dict) -> dict:
    """Canned answers for the post-application features; text is quoted from the bank."""
    b = _first_bullet(profile)
    cite = [b["id"]] if b.get("id") else []
    if purpose == "radar":
        return {"kind": "interview", "job": 1, "confidence": 0.7, "reason": "mock"}
    if purpose == "prep":
        return {"company_brief": ["Mock brief."], "what_they_care_about": ["discovery"],
                "likely_questions": [{"question": "Why this role?", "why": "motivation",
                                      "answer_outline": b["text"], "source_ids": cite, "story": ""}],
                "gaps_to_address": [], "questions_to_ask": ["What does success look like?"],
                "demo_outline": ["Recap discovery"], "discovery_questions": ["What happens today?"]}
    if purpose == "stories":
        return {"stories": [{"title": "Requirements interviews with clinics", "situation": b["text"], "task": "Find needs.",
                             "action": b["text"], "result": "The clinics got what they needed.",
                             "source_ids": cite, "tags": ["discovery"]}]}
    if purpose == "mock":
        return {"feedback": "", "strengths": [], "improve": [], "beyond_bank": [],
                "next_question": "Tell me about a technical evaluation you ran.", "done": False}
    if purpose == "followup":
        return {"subject": "Following up", "body": b["text"], "linkedin_note": "Following up on my application.",
                "source_ids": cite}
    if purpose == "thanks":
        return {"subject": "Thank you", "body": "Thank you for the conversation today.", "source_ids": []}
    if purpose == "intel":
        return {"sector": "healthtech", "product": "A scheduling platform for clinics.", "customers": "hospitals",
                "integrations": [{"name": "Okta", "status": "yes"}],
                "tools": [{"category": "chat", "value": "Slack", "confidence": "medium"}], "notes": ""}
    if purpose == "glassdoor":
        return {"overall_rating": 4.1, "recommend_pct": 80, "ceo_approval_pct": None, "review_count": 120,
                "salaries": [{"title": "Solutions Engineer", "base_low": 100000, "base_high": 130000,
                              "total_low": None, "total_high": None, "count": 12}],
                "pros": ["good people"], "cons": ["slow promotions"], "interview_difficulty": 3.0,
                "interview_experience": "", "interview_questions": ["Walk me through a demo."], "as_of": ""}
    if purpose == "negotiate":
        return {"summary": "Mock.", "ask": {"base": None, "variable": None, "other": ""},
                "talking_points": [{"text": b["text"], "source_ids": cite}], "script": "Thank you for the offer.",
                "risks": []}
    if purpose == "learn":
        return {"why": "Mock.", "resources": [{"title": "Official docs", "kind": "docs", "provider": "vendor", "url": "",
                                               "hours": 2, "note": ""}],
                "mini_project": {"title": "Build a small demo", "steps": ["Do it"], "evidence": "a demo"},
                "certification": {"name": "", "provider": "", "worth_it": False, "note": ""}}
    if purpose == "case":
        return {"title": "A case study", "summary": b["text"], "context": "Context.", "problem": "Problem.",
                "approach": ["Step one."], "outcome": "It worked.", "skills": ["Discovery"], "source_ids": cite}
    if purpose in ("equity", "funding"):
        return {"stage_guess": "late", "last_round": {"series": "Series E", "date": "2021-06", "amount_usd": 100000000,
                                                       "post_money_usd": 2000000000},
                "total_raised_usd": 300000000, "investors": ["Example Ventures"], "founded_year": 2014,
                "employees": "500-1000", "public": {"is_public": False, "ticker": "", "exchange": ""},
                "acquired": {"by": "", "date": ""}, "ipo_signals": ["Hired a CFO with IPO experience (2025)"],
                "notes": "", "confidence": "low"}
    if purpose == "ask":
        import re
        m = re.search(r"^Question: (.*)$", prompt, re.M)
        draft = bool(m and re.search(r"\bwhy\b|\bwrite\b", m.group(1), re.I))
        return {"kind": "draft" if draft else "info", "answer": b["text"], "source_ids": cite,
                "questions_for_you": ["Have you used the product yourself?"] if draft else [],
                "suggestions": ["What should I ask them in the interview?"]}
    if purpose == "rewrite":       # the cited bullet, word for word: always supported
        return {"text": b.get("text", ""), "source_ids": cite, "note": "(demo) Uses your career bank's own words."}
    if purpose == "explain":
        return {"meaning": "(demo) Employers usually mean hands-on experience, and often accept close equivalents.",
                "evidence": b.get("text", "Nothing in your career bank speaks to this yet."), "source_ids": cite,
                "gap": ""}
    if purpose == "discover":
        return {"companies": [{"name": "Example Healthtech Co", "domain": "example-healthtech.com", "sector": "healthtech",
                               "employer_type": "company", "why": "mock"},
                              {"name": "Example State University", "domain": "example.edu", "sector": "Higher education",
                               "employer_type": "higher_ed", "why": "mock: a large central IT and analytics office"}],
                "job_boards": [{"name": "Example Higher Ed Jobs", "url": "https://jobs.example.org", "focus": "college and university jobs",
                                "why": "mock: staff roles at colleges are posted here"}],
                "higher_ed": {"relevant": True, "why": "(demo) Universities hire many people for roles like these."}}
    return {}


def gap(prompt: str) -> dict:
    """Echo the candidate's first answer as the draft; ask one follow-up on the first round only."""
    import re
    answers = re.findall(r"^Candidate: (.*)$", prompt, re.M)
    first = answers[0].rstrip(".") + "." if answers else ""
    opening_only = len(answers) == 1
    return {"draft": [{"text": first, "experience_id": ""}] if first else [],
            "questions": ["Roughly how many people or systems did that involve?"] if opening_only else [],
            "complete": not opening_only, "coverage": "Mock engine: echoes your words."}


def score(profile: dict) -> dict:
    exps = bank.experiences(profile)
    first = exps[0]["bullets"][0]["id"] if exps and exps[0].get("bullets") else ""
    return {
        "score": 78, "one_line": "Good fit: discovery and integrations line up; no sales-team time",
        "summary": "Mock analysis. The role's discovery and integration work matches the bank.",
        "angle": "Hands-on systems analyst who knows what customers need from a solutions engineer.",
        "level": "mid",
        "priorities": ["technical discovery", "product demonstrations", "integrations"],
        "must_haves": [{"item": "Experience running technical discovery", "verdict": "met",
                        "evidence_ids": [first] if first else [], "note": ""},
                       {"item": "2+ years in a pre-sales role", "verdict": "partial",
                        "evidence_ids": [], "note": "related work, not in a sales team"}],
        "gaps": ["no time in a sales team"], "red_flags": [],
        "keywords": ["technical discovery", "demonstrations", "REST APIs", "SSO", "RFP", "Salesforce"],
        "keywords_in_bank": ["technical discovery", "demonstrations", "REST APIs", "SSO", "RFP"],
        "location": {"verdict": "yes", "note": "mock"},
        "comp": {"stated": False, "min": None, "max": None, "note": ""},
    }


def draft(profile: dict) -> dict:
    exps = [e for e in bank.experiences(profile) if not e.get("optional")]
    out_exps = []
    for i, e in enumerate(exps):
        take = 4 if i == 0 else 2
        out_exps.append({"id": e["id"], "bullets": [{"text": b["text"], "source_ids": [b["id"]]}
                                                    for b in (e.get("bullets") or [])[:take]]})
    pos = profile.get("positioning") or []
    summary = pos[0] if pos else {"id": "", "text": "Summary."}
    letter = [{"text": p["text"], "source_ids": [p["id"]]} for p in pos[1:3]] or \
             [{"text": "I would welcome a conversation about the role.", "source_ids": []}]
    return {
        "headline": "Clinical systems · SSO integrations · Vendor evaluations",
        "summary": {"text": summary["text"], "source_ids": [summary["id"]] if summary.get("id") else []},
        "competencies": [s["id"] for s in (profile.get("skills") or [])[:7]],
        "experiences": out_exps,
        "letter": letter,
    }
