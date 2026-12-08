from __future__ import annotations

import logging
import re

from . import bank, db
from .config import Config, load_answers, load_guidance, load_profile
from .prompts import ANSWER_SCHEMA, DRAFT_SCHEMA, answer_prompt, draft_prompt
from .util import now_iso

log = logging.getLogger(__name__)

# Form fields the filler handles itself, or that no tool should answer.
_STANDARD_FIELD = re.compile(
    r"^(first[_ ]?name|last[_ ]?name|preferred[_ ]?(first[_ ]?)?name|full[_ ]?name|name|email|phone|"
    r"resume(/cv)?|cv|cover[_ ]?letter|linkedin( profile)?( url)?|website|portfolio|github|location|"
    r"city|address|country|state|zip)", re.I)
_EEO = re.compile(r"gender|race|ethnic|veteran|disab|hispanic|latino|pronoun|sexual|orientation|"
                  r"transgender|date of birth|\bage\b|self[- ]identif|demographic|voluntary", re.I)
_EEO_OPTIONS = re.compile(r"^(male|female|non-?binary|decline to (self[- ]identify|answer|state)|"
                          r"i (don't|do not) wish to answer|prefer not to (say|answer))$", re.I)


def draft_packet(job_id: int, engine, cfg: Config, notes: str = "", task_id: int | None = None) -> int:
    """Draft a resume and letter for a job; returns the new packet id."""
    job = db.job(job_id)
    profile = load_profile(cfg)
    issues = bank.problems(profile)
    if issues:
        raise ValueError("career bank is incomplete: " + "; ".join(issues[:3]))

    prev = db.latest_packet(job_id)
    previous = None
    if prev and (prev.get("resume") or prev.get("letter")):
        previous = {**(prev.get("resume") or {}), "letter": (prev.get("letter") or {}).get("paragraphs")}
    from . import variants
    vname, v = variants.for_company(job["company"], cfg)
    out = engine.call("draft", draft_prompt(job, profile, load_guidance(cfg), job.get("fit") or {}, cfg,
                                            notes=notes, previous=previous,
                                            variant_block=variants.prompt_block(vname, v, profile)),
                      DRAFT_SCHEMA, model=cfg["ai"]["models"].get("draft", "opus"), job_id=job_id)
    resume, letter = normalise(out, profile)
    version = (prev["version"] + 1) if prev else 1
    packet_id = db.insert("packets", {
        "job_id": job_id, "version": version, "resume": resume, "letter": letter,
        "keywords": keyword_coverage(job.get("fit") or {}, resume, letter),
        "feedback": notes or None, "stale": 1, "created_at": now_iso(), "updated_at": now_iso(),
        "variant": vname, "task_id": task_id,
    })
    db.event(job_id, "drafted", f"version {version}" + (f", notes: {notes[:80]}" if notes else ""))
    return packet_id


def normalise(out: dict, profile: dict) -> tuple[dict, dict]:
    """Shape the model's output for storage: bank order for jobs, tidy text."""
    order = {e["id"]: i for i, e in enumerate(bank.experiences(profile))}
    exps = []
    for e in out.get("experiences") or []:
        bullets = [{"text": _clean(b.get("text")), "source_ids": list(b.get("source_ids") or [])}
                   for b in e.get("bullets") or [] if _clean(b.get("text"))]
        if bullets:
            exps.append({"id": e.get("id"), "bullets": bullets})
    exps.sort(key=lambda e: order.get(e["id"], 99))
    summary = out.get("summary") or {}
    resume = {
        "headline": _clean(out.get("headline")),
        "summary": {"text": _clean(summary.get("text")), "source_ids": list(summary.get("source_ids") or [])},
        "competencies": list(dict.fromkeys(out.get("competencies") or [])),
        "experiences": exps,
    }
    letter = {"paragraphs": [{"text": _clean(p.get("text")), "source_ids": list(p.get("source_ids") or [])}
                             for p in out.get("letter") or [] if _clean(p.get("text"))]}
    return resume, letter


def _clean(s) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return re.sub(r"^[•\-–*]\s*", "", s)


def packet_text(resume: dict, letter: dict, profile: dict | None = None) -> str:
    parts = [resume.get("headline", ""), (resume.get("summary") or {}).get("text", "")]
    skills = bank.skills_by_id(profile or {})
    parts += [skills.get(s, {}).get("name", "") for s in resume.get("competencies") or []]
    for e in resume.get("experiences") or []:
        parts += [b.get("text", "") for b in e.get("bullets") or []]
    parts += [p.get("text", "") for p in (letter or {}).get("paragraphs") or []]
    return "\n".join(p for p in parts if p)


def keyword_coverage(fit: dict, resume: dict, letter: dict, profile: dict | None = None) -> dict:
    """Three buckets: used in the packet; in the bank but unused; not in the bank at all."""
    text = packet_text(resume, letter, profile).lower()
    in_bank = {k.lower() for k in fit.get("keywords_in_bank") or []}
    covered, unused, gaps = [], [], []
    for kw in fit.get("keywords") or []:
        if kw.lower() in text:
            covered.append(kw)
        elif kw.lower() in in_bank:
            unused.append(kw)
        else:
            gaps.append(kw)
    return {"covered": covered, "in_bank_unused": unused, "gaps": gaps}


def custom_questions(job: dict) -> list[dict]:
    """Greenhouse form questions worth drafting an answer for."""
    out = []
    for q in job.get("questions") or []:
        label = (q.get("label") or "").strip()
        if not label or q.get("type") == "input_file":
            continue
        if _STANDARD_FIELD.match(label) or _STANDARD_FIELD.match(q.get("id") or "") or _EEO.search(label):
            continue
        if any(_EEO_OPTIONS.match((o or "").strip()) for o in q.get("options") or []):
            continue
        out.append(q)
    return out


def draft_answers(job_id: int, engine, cfg: Config, extra_question: str | None = None) -> dict:
    """Draft answers for the job's custom form questions (or one pasted question)."""
    job = db.job(job_id)
    packet = db.latest_packet(job_id)
    if not packet:
        raise ValueError("no packet yet")
    answers = dict(packet.get("answers") or {})
    if extra_question:
        qid = "asked-new"            # the real id is given when the answer is stored (see the merge below)
        questions = [{"id": qid, "label": extra_question.strip(), "type": "textarea", "options": []}]
    else:
        questions = [{"id": q["id"], "label": q["label"], "type": q.get("type"), "options": q.get("options") or []}
                     for q in custom_questions(job)]
    if not questions:
        return answers
    from . import answerlib
    out = engine.call("answer", answer_prompt(questions, job, load_profile(cfg), load_answers(cfg),
                                              load_guidance(cfg), prior=answerlib.prompt_block(questions, job_id)),
                      ANSWER_SCHEMA, model=cfg["ai"]["models"].get("answer", "sonnet"), job_id=job_id)
    by_id = {q["id"]: q for q in questions}
    from . import truth
    profile = load_profile(cfg)
    # Words an answer may repeat without citing the bank: the question, the role, and the person's standard answers.
    pool = " ".join([job.get("company") or "", job.get("title") or ""]
                    + [str(v) for v in (load_answers(cfg) or {}).values() if v])
    drafted = {}
    for a in out.get("answers") or []:
        q = by_id.get(a.get("id"))
        if not q:
            continue
        answer = (a.get("answer") or "").strip()
        if q["options"] and answer and answer not in q["options"]:
            match = next((o for o in q["options"] if o.lower() == answer.lower()), None)
            answer, a["needs_user"] = (match or ""), (match is None) or a.get("needs_user")
        # The same rules as a packet line. A flagged answer is shown with its flags and left for the person to
        # copy or rewrite; the filler never types it.
        problems = truth.text_flags(answer, a.get("source_ids") or [], profile,
                                    extra_pool=pool + " " + q["label"]) if answer else []
        drafted[q["id"]] = {"label": q["label"], "type": q.get("type"), "options": q["options"],
                            "answer": answer, "needs_user": bool(a.get("needs_user")) or not answer or bool(problems),
                            "source_ids": a.get("source_ids") or [], "note": a.get("note") or "",
                            "checked": True, "flags": problems}
    # The model call takes a while, and other answers (another pasted question, a new version) may have been
    # stored meanwhile. Merge into what is stored now, under the write lock, so no write is lost: re-read the
    # latest packet and add only the questions this call answered.
    with db._write_lock:
        target = db.latest_packet(job_id) or packet
        answers = dict(target.get("answers") or {})
        for qid, a in drafted.items():
            if qid == "asked-new":
                taken = [int(k.split("-")[1]) for k in answers if re.fullmatch(r"asked-\d+", k)]
                qid = "asked-" + str(max(taken, default=0) + 1)
            answers[qid] = a
        db.update("packets", target["id"], {"answers": answers, "updated_at": now_iso()})
    db.event(job_id, "answers_drafted", f"{len(questions)} question(s), version {target['version']}")
    return answers
