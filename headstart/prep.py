"""Interview Prep Studio: prep packets, the STAR story bank, mock interviews, thank-you notes.

Everything said about the candidate cites career-bank ids and goes through truth.text_flags; problems are
shown next to the text, the same way a packet's flags are."""
from __future__ import annotations

from . import bank, db, persona, truth
from .config import Config, load_guidance, load_profile
from .prompts_more import (MOCK_MODES, MOCK_SCHEMA, PREP_SCHEMA, STORIES_SCHEMA, THANKS_SCHEMA, mock_prompt,
                           prep_prompt, stories_prompt, thanks_prompt)
from .util import now_iso

MAX_MOCK_TURNS = 8


def mock_modes(cfg: Config) -> list[str]:
    """The mock-interview modes this person sees (three standard ones, plus any they switched on)."""
    return [m for m in MOCK_MODES if m in persona.mock_modes(cfg)]


def _model(cfg: Config, purpose: str, default: str = "sonnet") -> str:
    return cfg["ai"]["models"].get(purpose, default)


# ---- story bank ------------------------------------------------------------------

def stories() -> list[dict]:
    return db.q("SELECT * FROM stories ORDER BY id")


def story_flags(s: dict, profile: dict) -> list[str]:
    text = " ".join(str(s.get(k) or "") for k in ("situation", "task", "action", "result"))
    return truth.text_flags(text, s.get("source_ids") or [], profile)


def build_stories(engine, cfg: Config, focus: str = "") -> list[int]:
    profile = load_profile(cfg)
    have = [s["title"] for s in stories()]
    out = engine.call("stories", stories_prompt(profile, have, focus, cfg, load_guidance(cfg)), STORIES_SCHEMA, model=_model(cfg, "stories", "opus"))
    ids = []
    for s in out.get("stories") or []:
        if not (s.get("title") and s.get("action")):
            continue
        row = {k: " ".join(str(s.get(k) or "").split()) for k in ("title", "situation", "task", "action", "result")}
        row.update(source_ids=list(s.get("source_ids") or []), tags=list(s.get("tags") or [])[:4], created_at=now_iso())
        row["flags"] = story_flags(row, profile)
        ids.append(db.insert("stories", row))
    return ids


def edit_story(sid: int, fields: dict, cfg: Config) -> dict:
    s = db.q1("SELECT * FROM stories WHERE id=?", (sid,))
    if not s:
        raise KeyError(sid)
    upd = {k: " ".join(str(fields[k]).split()) for k in ("title", "situation", "task", "action", "result") if k in fields}
    merged = {**s, **upd}
    # The person's own edits are their statement; the rule checks still run so they can see them.
    upd.update(edited=1, updated_at=now_iso(), flags=story_flags(merged, load_profile(cfg)))
    db.update("stories", sid, upd)
    return db.q1("SELECT * FROM stories WHERE id=?", (sid,))


def delete_story(sid: int) -> None:
    db.x("DELETE FROM stories WHERE id=?", (sid,))


# ---- prep packet -------------------------------------------------------------------

def latest(job_id: int, kind: str = "prep") -> dict | None:
    return db.q1("SELECT * FROM drafts WHERE job_id=? AND kind=? ORDER BY id DESC LIMIT 1", (job_id, kind))


def build_prep(job_id: int, engine, cfg: Config, interview_id: int | None = None) -> dict:
    from . import intel, interviews
    job = db.job(job_id)
    profile = load_profile(cfg)
    iv = interviews.get(interview_id) if interview_id else None
    card = intel.card(job["company"], cfg)
    gd = ((card or {}).get("glassdoor") or {}).get("interview_questions") or []
    out = engine.call("prep", prep_prompt(job, profile, job.get("fit") or {}, stories(), intel.summary_text(card),
                                          iv, gd, cfg),
                      PREP_SCHEMA, model=_model(cfg, "prep", "opus"), job_id=job_id)
    flags = {}
    for i, q in enumerate(out.get("likely_questions") or []):
        f = truth.text_flags(q.get("answer_outline") or "", q.get("source_ids") or [], profile)
        if f:
            flags[f"q{i}"] = f
    for i, g in enumerate(out.get("gaps_to_address") or []):
        f = truth.text_flags(g.get("honest_answer") or "", g.get("source_ids") or [], profile)
        if f:
            flags[f"g{i}"] = f
    did = db.insert("drafts", {"job_id": job_id, "kind": "prep", "payload": {**out, "interview_id": interview_id},
                               "flags": flags, "created_at": now_iso()})
    db.event(job_id, "prep_ready", f"{len(out.get('likely_questions') or [])} likely questions")
    return db.q1("SELECT * FROM drafts WHERE id=?", (did,))


# ---- mock interviews ------------------------------------------------------------------

def mock_turn(job_id: int, mode: str, thread: list[dict], engine, cfg: Config) -> dict:
    if mode not in mock_modes(cfg):
        raise ValueError("unknown interview mode")
    clean = []
    for t in thread or []:
        if isinstance(t, dict) and str(t.get("q") or "").strip():
            clean.append({"q": str(t["q"]).strip()[:1500], "a": str(t.get("a") or "").strip()[:5000]})
    clean = clean[:MAX_MOCK_TURNS]
    if clean and not clean[-1]["a"]:
        raise ValueError("answer the question first")
    job = db.job(job_id)
    out = engine.call("mock", mock_prompt(job, load_profile(cfg), mode, clean, MAX_MOCK_TURNS, cfg), MOCK_SCHEMA,
                      model=_model(cfg, "mock"), job_id=job_id)
    done = bool(out.get("done")) or len(clean) >= MAX_MOCK_TURNS
    result = {"feedback": out.get("feedback") or "", "strengths": out.get("strengths") or [],
              "improve": out.get("improve") or [], "beyond_bank": out.get("beyond_bank") or [],
              "next_question": out.get("next_question") or "", "done": done, "turn": len(clean)}
    if done:
        db.insert("drafts", {"job_id": job_id, "kind": "mock", "payload": {"mode": mode, "thread": clean,
                                                                          "last": result}, "created_at": now_iso()})
        db.event(job_id, "mock_interview", f"{mode}, {len(clean)} answers")
    return result


# ---- thank-you notes --------------------------------------------------------------------

def thanks(interview_id: int, engine, cfg: Config) -> dict:
    from . import interviews
    iv = interviews.get(interview_id)
    if not iv:
        raise KeyError(interview_id)
    job = db.job(iv["job_id"])
    profile = load_profile(cfg)
    out = engine.call("thanks", thanks_prompt(job, profile, iv), THANKS_SCHEMA, model=_model(cfg, "thanks"),
                      job_id=job["id"])
    payload = {"subject": (out.get("subject") or "").strip(), "body": (out.get("body") or "").strip(),
               "source_ids": list(out.get("source_ids") or []), "interview_id": interview_id}
    notes = " ".join(x for x in (iv.get("notes"), iv.get("debrief")) if x)
    flags = truth.text_flags(payload["body"], payload["source_ids"], profile, extra_pool=notes + " " + job["company"])
    did = db.insert("drafts", {"job_id": job["id"], "kind": "thanks", "payload": payload, "flags": flags,
                               "created_at": now_iso()})
    return db.q1("SELECT * FROM drafts WHERE id=?", (did,))


def sources_for(ids, profile: dict) -> list[dict]:
    idx = bank.index(profile)
    return [{"id": i, "text": idx.get(i, "(not in career bank)")} for i in ids or []]
