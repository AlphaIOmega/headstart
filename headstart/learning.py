"""Learning plans for the gaps the person said they cannot speak to yet, plus certifications."""
from __future__ import annotations

from datetime import datetime

from . import db, gaps
from .config import Config, load_profile
from .prompts_more import LEARN_SCHEMA, learn_prompt
from .util import now_iso

STATUSES = ("planned", "in_progress", "done", "dropped")


def items() -> list[dict]:
    return db.q("SELECT * FROM learning ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'planned' THEN 1 "
                "WHEN 'done' THEN 2 ELSE 3 END, id")


def candidates(limit: int = 12) -> list[dict]:
    """Gaps marked "can't" that have no plan yet, most-asked first."""
    have = {gaps.key(r["term"]) for r in db.q("SELECT term FROM learning")}
    found = gaps.collect()
    out = []
    for r in db.q("SELECT * FROM gap_reviews WHERE status='cant'"):
        if r["key"] in have:
            continue
        g = found.get(r["key"]) or {}
        out.append({"term": r["term"], "jobs": len(g.get("jobs") or []), "context": g.get("context") or []})
    out.sort(key=lambda g: -g["jobs"])
    return out[:limit]


def plan(term: str, engine, cfg: Config) -> int:
    g = gaps.collect().get(gaps.key(term)) or {}
    out = engine.call("learn", learn_prompt(term, g.get("context") or [], load_profile(cfg), cfg), LEARN_SCHEMA,
                      model=cfg["ai"]["models"].get("learn", "sonnet"))
    existing = db.scalar("SELECT id FROM learning WHERE term=?", (term,))
    if existing:
        db.update("learning", existing, {"plan": out, "updated_at": now_iso()})
        return existing
    return db.insert("learning", {"term": term, "kind": "skill", "plan": out, "status": "planned",
                                  "created_at": now_iso(), "updated_at": now_iso()})


def add_cert(name: str, target_date: str = "", notes: str = "") -> int:
    return db.insert("learning", {"term": name.strip(), "kind": "cert", "status": "planned",
                                  "target_date": target_date or None, "notes": notes or None,
                                  "created_at": now_iso(), "updated_at": now_iso()})


def update(item_id: int, status: str | None = None, progress: int | None = None, notes: str | None = None,
           target_date: str | None = None) -> dict:
    fields: dict = {"updated_at": now_iso()}
    if status in STATUSES:
        fields["status"] = status
        if status == "done":
            fields.update(done_at=now_iso(), progress=100)
    if progress is not None:
        fields["progress"] = max(0, min(100, int(progress)))
    if notes is not None:
        fields["notes"] = notes.strip() or None
    if target_date is not None:
        fields["target_date"] = target_date or None
    db.update("learning", item_id, fields)
    return db.q1("SELECT * FROM learning WHERE id=?", (item_id,))


def delete(item_id: int) -> None:
    db.x("DELETE FROM learning WHERE id=?", (item_id,))


def snapshot() -> None:
    """Once a day: how many gaps are open, so the trend can be charted."""
    open_cards, reviewed = gaps.deck()
    trend = db.kv_get("gap_trend") or []
    today = datetime.now().strftime("%Y-%m-%d")
    point = {"day": today, "open": len(open_cards), "cant": sum(1 for r in reviewed if r["status"] == "cant"),
             "answered": sum(1 for r in reviewed if r["status"] == "answered"),
             "learning": db.scalar("SELECT COUNT(*) FROM learning WHERE status IN ('planned','in_progress')") or 0}
    trend = [t for t in trend if t["day"] != today] + [point]
    db.kv_set("gap_trend", trend[-400:])


def trend() -> list[dict]:
    return db.kv_get("gap_trend") or []
