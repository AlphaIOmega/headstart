"""Ask (named after the connected AI on the page): a conversation about one job (posting, fit, packet, company in view) or about the
search in general. Drafts meant to be sent go through the same truth rules as a packet; problems are
shown beside the answer, never hidden."""
from __future__ import annotations

from . import bank, db, truth
from .config import Config, load_guidance, load_profile
from .prompts import posting_block
from .prompts_more import ASK_SCHEMA, ask_prompt
from .util import clip, now_iso

MAX_TURNS = 40
QUICK_JOB = ["Why did you decide to apply to this role?", "Why do you want to work at this company?",
             "Write a 60-second 'tell me about yourself' for this role",
             "What will worry the hiring manager about me, and how do I answer it?",
             "What should I ask them in the interview?", "Summarize what this role really needs"]
QUICK_GENERAL = ["Which roles in my pipeline should I focus on this week?", "How do I tell my career story for the roles I want?",
                 "Write a short LinkedIn headline for my search", "What should I learn first to close my biggest gaps?"]


def get(chat_id: int) -> dict | None:
    return db.q1("SELECT * FROM chats WHERE id=?", (chat_id,))


def latest_for(job_id: int | None) -> dict | None:
    if job_id:
        return db.q1("SELECT * FROM chats WHERE job_id=? ORDER BY updated_at DESC, id DESC LIMIT 1", (job_id,))
    return db.q1("SELECT * FROM chats WHERE job_id IS NULL ORDER BY updated_at DESC, id DESC LIMIT 1")


def create(job_id: int | None) -> int:
    return db.insert("chats", {"job_id": job_id, "thread": [], "created_at": now_iso(), "updated_at": now_iso()})


def recent(limit: int = 30) -> list[dict]:
    return db.q("SELECT c.*, j.title job_title, j.company FROM chats c LEFT JOIN jobs j ON j.id=c.job_id "
                "WHERE c.thread IS NOT NULL AND c.thread<>'[]' ORDER BY c.updated_at DESC LIMIT ?", (limit,))


def delete(chat_id: int) -> None:
    db.x("DELETE FROM chats WHERE id=?", (chat_id,))


def job_context(job: dict, cfg: Config) -> tuple[str, str]:
    """(prompt context, extra pool of company/posting words a draft may repeat)."""
    from . import intel
    fit = job.get("fit") or {}
    parts = [posting_block(job, limit=7000)]
    if fit:
        parts.append("<fit_analysis>\n" + "\n".join(x for x in (
            f"Fit score: {fit.get('score')}", f"Summary: {fit.get('summary', '')}", f"Positioning: {fit.get('angle', '')}",
            "Priorities: " + "; ".join(fit.get("priorities") or []), "Gaps: " + "; ".join(fit.get("gaps") or []),
            "Reasons to hesitate: " + "; ".join(fit.get("red_flags") or [])) if x.split(": ", 1)[-1]) + "\n</fit_analysis>")
    p = db.latest_packet(job["id"])
    if p and (p.get("resume") or {}).get("summary"):
        letter = " ".join(x.get("text", "") for x in (p.get("letter") or {}).get("paragraphs") or [])
        parts.append("<their_packet>\nResume summary: " + (p["resume"]["summary"].get("text") or "")
                     + "\nCover letter: " + clip(letter, 2500) + "\n</their_packet>")
    try:
        card = intel.card(job["company"], cfg)
        parts.append("<company_notes>\n" + intel.summary_text(card) + "\n</company_notes>")
    except Exception:
        card = None
    status = f"Where this application stands: {job['status'].replace('_', ' ')}" + (f", outcome {job['outcome']}" if job.get("outcome") else "")
    parts.append(status)
    pool = " ".join(str(job.get(k) or "") for k in ("company", "title", "description", "location", "comp"))
    return "\n\n".join(parts), pool


def general_context() -> str:
    rows = db.q("SELECT company, title, status, fit_score, outcome FROM jobs WHERE status IN "
                "('new','ready','approved','filled','applied') ORDER BY COALESCE(fit_score,0) DESC LIMIT 25")
    lines = [f"- {r['title']} at {r['company']}: {r['status']}" + (f", fit {r['fit_score']}" if r['fit_score'] is not None else "")
             + (f", {r['outcome']}" if r["outcome"] else "") for r in rows]
    gaps = [r["term"] for r in db.q("SELECT term FROM gap_reviews WHERE status='cant' LIMIT 15")]
    out = "<pipeline>\nRoles in play:\n" + ("\n".join(lines) or "- none yet")
    if gaps:
        out += "\nGaps the candidate says they cannot speak to yet: " + ", ".join(gaps)
    return out + "\n</pipeline>"


def turn(chat_id: int, question: str, engine, cfg: Config, deep: bool = False) -> dict:
    question = " ".join((question or "").split())[:4000]
    if not question:
        raise ValueError("type a question first")
    chat = get(chat_id)
    if not chat:
        raise KeyError(chat_id)
    thread = chat.get("thread") or []
    if len(thread) >= MAX_TURNS:
        raise ValueError("this conversation is long; start a new one")
    profile = load_profile(cfg)
    job = db.job(chat["job_id"]) if chat.get("job_id") else None
    context, pool = job_context(job, cfg) if job else (general_context(), "")
    model = cfg["ai"]["models"].get("ask_deep" if deep else "ask", "opus" if deep else "sonnet")
    out = engine.call("ask", ask_prompt(question, thread, profile, load_guidance(cfg), context, cfg), ASK_SCHEMA,
                      model=model, job_id=chat.get("job_id"))
    answer = (out.get("answer") or "").strip()
    ids = [i for i in out.get("source_ids") or [] if i]
    kind = out.get("kind") if out.get("kind") in ("draft", "advice", "info") else "info"
    said = " ".join(t.get("q", "") for t in thread) + " " + question
    flags = truth.text_flags(answer, ids, profile, extra_pool=pool + " " + said) if kind == "draft" else []
    idx = bank.index(profile)
    t = {"q": question, "a": answer, "kind": kind, "source_ids": ids, "flags": flags,
         "sources": [{"id": i, "text": idx.get(i, "(not in career bank)")} for i in ids],
         "questions_for_you": [q for q in out.get("questions_for_you") or [] if q][:3],
         "suggestions": [q for q in out.get("suggestions") or [] if q][:3], "deep": deep, "at": now_iso()}
    thread.append(t)
    fields = {"thread": thread, "updated_at": now_iso()}
    if not chat.get("title"):
        fields["title"] = clip(question, 80)
    db.update("chats", chat_id, fields)
    if job:
        db.event(job["id"], "asked", clip(question, 80))
    return t


def save_to_library(chat_id: int, index: int) -> bool:
    from . import answerlib
    chat = get(chat_id)
    t = (chat.get("thread") or [])[index]
    job = db.job(chat["job_id"]) if chat.get("job_id") else None
    return bool(answerlib.add(t["q"], t["a"], chat.get("job_id"), (job or {}).get("company", ""), t.get("source_ids")))
