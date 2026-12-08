"""Answer memory: application-form answers the person has used, reused for similar questions."""
from __future__ import annotations

import re

from . import db
from .util import now_iso

_STOP = set("a an the and or of to in for on at with your you we our is are be this that what why how do does "
            "did have has please tell us about describe any if which would as it its from by".split())


def qnorm(q: str) -> str:
    return " ".join(w for w in re.findall(r"[a-z0-9]+", (q or "").lower()) if w not in _STOP)


def _sim(a: str, b: str) -> float:
    A, B = set(a.split()), set(b.split())
    return len(A & B) / len(A | B) if A and B else 0.0


def add(question: str, answer: str, job_id: int | None = None, company: str = "", source_ids=None) -> int | None:
    question, answer = question.strip(), answer.strip()
    if not question or not answer:
        return None
    qn = qnorm(question)
    if db.scalar("SELECT id FROM answer_library WHERE qnorm=? AND answer=?", (qn, answer)):
        return None
    return db.insert("answer_library", {"question": question, "qnorm": qn, "answer": answer, "job_id": job_id,
                                        "company": company or None, "source_ids": list(source_ids or []),
                                        "created_at": now_iso()})


def record_used(job_id: int, qids: list[str]) -> int:
    """The candidate's explicit "I used these answers": each ticked answer of the latest packet goes into the
    library for this employer (or, if the same answer is already there, counts one more use). Nothing is saved
    without being ticked. Returns how many answers were recorded."""
    job = db.job(job_id)
    answers = ((db.latest_packet(job_id) or {}).get("answers") or {})
    n = 0
    for qid in dict.fromkeys(qids):
        a = answers.get(qid)
        if not a or not (a.get("answer") or "").strip():
            continue
        lib_id = add(a.get("label", ""), a["answer"], job_id, job["company"], a.get("source_ids"))
        if lib_id is None:
            lib_id = db.scalar("SELECT id FROM answer_library WHERE qnorm=? AND answer=?",
                               (qnorm(a.get("label", "")), a["answer"].strip()))
        if lib_id:
            mark_used(lib_id)
            n += 1
    if n:
        db.event(job_id, "answers_used", f"you recorded {n} answer(s) as used")
    return n


def save_from_packet(job_id: int) -> int:
    """Free-text answers on the packet the person applied with (choices and blanks are skipped)."""
    job = db.job(job_id)
    p = db.latest_packet(job_id)
    n = 0
    for a in ((p or {}).get("answers") or {}).values():
        if a.get("answer") and not a.get("needs_user") and not a.get("options") and len(a["answer"]) > 40:
            if add(a.get("label", ""), a["answer"], job_id, job["company"], a.get("source_ids")):
                n += 1
    return n


def similar(question: str, limit: int = 3, exclude_job: int | None = None, threshold: float = 0.4) -> list[dict]:
    qn = qnorm(question)
    rows = db.q("SELECT * FROM answer_library ORDER BY id DESC LIMIT 500")
    scored = [(_sim(qn, r["qnorm"] or ""), r) for r in rows if r.get("job_id") != exclude_job or exclude_job is None]
    scored = [(s, r) for s, r in scored if s >= threshold]
    scored.sort(key=lambda x: -x[0])
    out = []
    for s, r in scored[:limit]:
        r["similarity"] = round(s, 2)
        out.append(r)
    return out


def prompt_block(questions: list[dict], exclude_job: int | None = None) -> str:
    seen, lines = set(), []
    for q in questions:
        for r in similar(q.get("label", ""), 2, exclude_job):
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            lines.append(f"Q: {r['question']}\nA (used for {r.get('company') or 'an earlier application'}): {r['answer']}")
    if not lines:
        return ""
    return ("<earlier_answers>\nAnswers the candidate approved and used on earlier applications. Reuse their wording "
            "where a question matches, adjusted to this company; the same truth rules apply, and cite the bank ids.\n"
            + "\n\n".join(lines[:6]) + "\n</earlier_answers>\n\n")


def mark_used(lib_id: int) -> None:
    db.x("UPDATE answer_library SET uses=uses+1 WHERE id=?", (lib_id,))


def all_rows(q: str = "") -> list[dict]:
    if q.strip():
        like = f"%{q.strip()}%"
        return db.q("SELECT * FROM answer_library WHERE question LIKE ? OR answer LIKE ? OR company LIKE ? "
                    "ORDER BY id DESC", (like, like, like))
    return db.q("SELECT * FROM answer_library ORDER BY id DESC")


def update(lib_id: int, answer: str) -> None:
    db.x("UPDATE answer_library SET answer=? WHERE id=?", (answer.strip(), lib_id))


def delete(lib_id: int) -> None:
    db.x("DELETE FROM answer_library WHERE id=?", (lib_id,))


def markdown() -> str:
    out = ["# Application answers", ""]
    for r in db.q("SELECT * FROM answer_library ORDER BY question"):
        out += [f"## {r['question']}", "", r["answer"], "",
                f"_Used for {r.get('company') or 'an application'}, {str(r['created_at'])[:10]}_", ""]
    return "\n".join(out)
