from __future__ import annotations

import logging

from . import db
from .config import Config, load_guidance, load_profile
from .prompts import SCORE_SCHEMA, score_prompt
from .util import now_iso

log = logging.getLogger(__name__)


def score_job(job_id: int, engine, cfg: Config) -> dict:
    """Ask the model for a fit analysis and store it. Engine errors propagate to the worker."""
    job = db.job(job_id)
    profile = load_profile(cfg)
    fit = engine.call("score", score_prompt(job, profile, load_guidance(cfg), cfg), SCORE_SCHEMA,
                      model=cfg["ai"]["models"].get("score", "haiku"), job_id=job_id,
                      effort=(cfg["ai"].get("effort") or {}).get("score"))
    score = max(0, min(100, int(fit.get("score") or 0)))
    fit["score"] = score
    fields = {"fit": fit, "fit_score": score, "scored_at": now_iso()}
    comp = fit.get("comp") or {}
    if not job.get("comp_max") and comp.get("stated") and comp.get("max"):
        fields["comp_min"], fields["comp_max"] = comp.get("min"), comp.get("max")
        if not job.get("comp"):
            fields["comp"] = f"{comp.get('min') or 0:,}–{comp['max']:,} USD"
    db.update("jobs", job_id, fields)
    db.event(job_id, "scored", f"{score}: {fit.get('one_line', '')}"[:200])
    return fit


def gap_keywords(fit: dict | None) -> list[str]:
    """Posting keywords the career bank does not support."""
    if not fit:
        return []
    have = {k.lower() for k in fit.get("keywords_in_bank") or []}
    return [k for k in fit.get("keywords") or [] if k.lower() not in have]
