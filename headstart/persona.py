"""Who this copy of Headstart is working for, in the words the prompts and pages use.

Nothing about a particular person or profession lives in the code. Setup writes the `target` block
and the search titles into config.yaml; these helpers turn them into short phrases, and fall back to
neutral wording when a line was left blank. Every function accepts cfg=None (neutral wording).
"""
from __future__ import annotations


def _t(cfg) -> dict:
    return ((cfg or {}).get("target") or {}) if cfg is not None else {}


def _titles(cfg) -> list[str]:
    if cfg is None:
        return []
    return [str(t).strip() for t in ((cfg.get("search") or {}).get("titles") or {}).get("core") or [] if str(t).strip()]


def app_name(cfg) -> str:
    return str((((cfg or {}).get("app") or {}) if cfg is not None else {}).get("name") or "").strip() or "Headstart"


def role(cfg) -> str:
    """A short name for the kind of role: "Solutions Engineer". "" when nothing is set."""
    r = str(_t(cfg).get("role") or "").strip()
    if r:
        return r
    titles = _titles(cfg)
    return titles[0].title() if titles else ""


def roles(cfg, fallback: str = "the roles this candidate wants") -> str:
    """"Solutions Engineer roles", or the fallback."""
    r = role(cfg)
    return f"{r} roles" if r else fallback


def summary(cfg) -> str:
    """One phrase for what is wanted: the person's own sentence, else the titles."""
    s = str(_t(cfg).get("summary") or "").strip().rstrip(".")
    if s:
        return s
    titles = _titles(cfg)
    if titles:
        return "roles titled " + ", ".join(titles[:8])
    return "roles that fit the career bank below"


def target_line(cfg) -> str:
    line = f"Target: {summary(cfg)}."
    t = _t(cfg)
    if t.get("no_management"):
        line += " Individual contributor, not people management."
    levels = [str(x) for x in t.get("levels") or [] if x]
    if levels:
        line += " Wanted seniority: " + ", ".join(levels) + "."
    return line


def background(cfg) -> str:
    return str(_t(cfg).get("background") or "").strip().rstrip(".")


def role_context(cfg) -> str:
    """A sentence for prompts about one role: what kind of role it is and where the candidate comes
    from. "" when neither is known (the career bank's POSITIONING section still says who they are)."""
    r, b = role(cfg), background(cfg)
    if r and b:
        return f"This is a {r} style role and the candidate is {b}."
    if r:
        return f"This is a {r} style role."
    if b:
        return f"The candidate is {b}."
    return ""


def about(cfg, who: str = "The candidate") -> str:
    """One or two sentences on what the person is after and where they come from. May be ""."""
    r, b = role(cfg), background(cfg)
    verb = "is" if who != "They" else "are"
    out = []
    if r or _titles(cfg) or _t(cfg).get("summary"):
        out.append(f"{who} {verb} looking for {summary(cfg)}.")
    if b:
        out.append(f"{who} {verb} {b}.")
    return " ".join(out)


def sectors(cfg) -> list[str]:
    return [str(s).strip() for s in _t(cfg).get("sectors") or [] if str(s).strip()]


def interview_themes(cfg) -> str:
    own = str(_t(cfg).get("interview_themes") or "").strip().rstrip(".")
    return own or ("a hard problem solved, working with stakeholders, a disagreement handled well, a mistake and "
                   "what it taught them, learning something fast, and the core skills their target roles ask for")


def red_flags(cfg) -> str:
    return str(_t(cfg).get("red_flags") or "").strip().strip(",")


def skill_categories(cfg) -> list[str]:
    own = [str(c).strip() for c in _t(cfg).get("skill_categories") or [] if str(c).strip()]
    return own or ["technical", "tools", "domain", "business"]


def presales(cfg) -> bool:
    """True when the person asked for the pre-sales mock-interview modes (discovery call, demo)."""
    return bool(set(_t(cfg).get("mock_modes") or []) & {"discovery", "demo"})


def mock_modes(cfg) -> dict[str, str]:
    """mode → who the model plays. Three standard modes, plus the pre-sales ones when asked for."""
    r = role(cfg)
    if presales(cfg):
        out = {
            "recruiter": "a recruiter running a 20-minute phone screen (motivation, background, logistics, pay expectations)",
            "hiring_manager": "the hiring manager for this role (fit, judgement, why the vendor side, how they work with sales)",
            "technical": "a senior solutions engineer on the panel (APIs, integrations, SSO, security reviews, troubleshooting)",
        }
    else:
        senior = f"a senior {r.lower()}" if r else "a senior practitioner"
        out = {
            "recruiter": "a recruiter running a 20-minute phone screen (motivation, background, logistics, pay expectations)",
            "hiring_manager": "the hiring manager for this role (fit, judgement, motivation, how they would work with the team)",
            "technical": f"{senior} on the panel, testing the core skills and knowledge this posting asks for",
        }
    extra = {
        "discovery": "a customer of this company in a discovery call: you are the buyer, the candidate is the solutions engineer running discovery. Answer their questions in character, reveal pain only when asked well, and give feedback on their discovery technique",
        "demo": "a buying committee watching the candidate's demo plan: they describe what they would show, you push back as the customer would",
    }
    for m in _t(cfg).get("mock_modes") or []:
        if m in extra:
            out[m] = extra[m]
    return out


def mock_labels(cfg) -> dict[str, str]:
    r = role(cfg)
    return {"recruiter": "Recruiter screen", "hiring_manager": "Hiring manager",
            "technical": f"Technical (senior {r})" if r else "Technical",
            "discovery": "Discovery role-play: you run discovery", "demo": "Demo plan: the buyers push back"}


def owner(profile: dict | None) -> str:
    return str(((profile or {}).get("identity") or {}).get("name") or "").strip()


def first_name(profile: dict | None) -> str:
    return (owner(profile).split() or [""])[0]
