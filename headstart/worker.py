"""Queue workers. One fast lane for quick local and network work, and N lanes for
model calls, so a five-minute draft never delays a notification."""
from __future__ import annotations

import logging
import threading

from . import db, notify, pipeline, scoring, tailor, truth
from .config import Config
from .llm import EngineError, EngineUnavailable, LimitReached, build_engine
from .util import iso_in

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3


class Worker:
    def __init__(self, cfg: Config, engine=None):
        self.cfg = cfg
        self.engine = engine or build_engine(cfg)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ---- lifecycle ----

    def start(self) -> None:
        db.requeue_running()
        lanes = [("hs-fast", {"exclude": db.LLM_KINDS})]
        lanes += [(f"hs-ai-{i + 1}", {"kinds": db.LLM_KINDS}) for i in range(int(self.cfg["ai"].get("workers", 2)))]
        for name, sel in lanes:
            t = threading.Thread(target=self._loop, args=(sel,), name=name, daemon=True)
            t.start()
            self._threads.append(t)
        log.info("worker lanes started: %s", ", ".join(n for n, _ in lanes))

    def stop(self) -> None:
        self._stop.set()

    def _loop(self, sel: dict) -> None:
        while not self._stop.is_set():
            try:
                if not self.run_one(**sel):
                    self._stop.wait(1.0)
            except Exception:
                log.exception("worker loop error")
                self._stop.wait(5.0)

    def drain(self, limit: int = 500) -> int:
        """Run queued tasks in this thread until none are runnable (tests, demo, scan --once)."""
        n = 0
        while n < limit and self.run_one():
            n += 1
        return n

    # ---- one task ----

    def run_one(self, kinds=None, exclude=None) -> bool:
        task = db.claim_task(kinds=kinds, exclude=exclude)
        if not task:
            return False
        kind, job_id = task["kind"], task.get("job_id")
        payload = task.get("payload") or {}
        try:
            self._dispatch(kind, job_id, payload, task["attempts"])
            db.finish_task(task["id"])
            if kind in db.LLM_KINDS:
                pipeline.mark_engine_up()
        except EngineUnavailable as e:
            until = pipeline.mark_engine_down(self.cfg, str(e), 15, "engine")
            db.finish_task(task["id"], error=str(e)[:300], retry_at=until, count_attempt=False)
            log.error("AI engine unavailable: %s", e)
        except LimitReached as e:
            until = pipeline.mark_engine_down(self.cfg, f"Usage limit reached ({e}).", 30, "limit")
            db.finish_task(task["id"], error=str(e)[:300], retry_at=until, count_attempt=False)
            log.warning("usage limit: %s", e)
        except Exception as e:
            retryable = isinstance(e, EngineError) or kind == "triage"
            if retryable and task["attempts"] < MAX_ATTEMPTS:
                db.finish_task(task["id"], error=str(e)[:300], retry_at=iso_in(minutes=2 * task["attempts"]))
                log.warning("%s for job %s failed (attempt %d), will retry: %s", kind, job_id, task["attempts"], e)
            elif kind == "verify" and isinstance(e, EngineError):
                self._verify_without_model(job_id)
                db.finish_task(task["id"], error=f"model check skipped: {e}"[:300])
            else:
                log.exception("%s for job %s failed", kind, job_id)
                db.finish_task(task["id"], error=str(e)[:300])
                if job_id:
                    db.update("jobs", job_id, {"stage": "error", "error": f"{kind}: {e}"[:300]})
                    db.event(job_id, "error", f"{kind}: {e}"[:200])
        return True

    def _dispatch(self, kind: str, job_id: int, payload: dict, attempt: int) -> None:
        cfg = self.cfg
        if kind == "triage":
            pipeline.triage(job_id, cfg, attempt=attempt)
        elif kind == "score":
            job = db.job(job_id)
            if not job or job["status"] in ("filtered", "closed", "skipped", "applied"):
                return
            fit = scoring.score_job(job_id, self.engine, cfg)
            pipeline.after_score(job_id, fit, cfg)
        elif kind == "draft":
            db.set_stage(job_id, "drafting")
            packet_id = tailor.draft_packet(job_id, self.engine, cfg, notes=payload.get("notes", ""))
            db.set_stage(job_id, "checking facts")
            db.enqueue("verify", job_id, priority=(db.job(job_id).get("priority") or 0) + 6,
                       payload={"packet_id": packet_id})
        elif kind == "verify":
            packet = db.packet(payload["packet_id"]) if payload.get("packet_id") else db.latest_packet(job_id)
            truth.check_packet(packet["id"], self.engine, cfg)
            db.enqueue("render", job_id, priority=500)
        elif kind == "render":
            db.set_stage(job_id, "rendering")
            pipeline.finish_packet(job_id, cfg)
        elif kind == "answer":
            tailor.draft_answers(job_id, self.engine, cfg, extra_question=payload.get("question"))
        elif kind == "intel":
            from . import intel
            company = payload.get("company") or (db.job(job_id) or {}).get("company")
            if company:
                intel.refresh(company, cfg, self.engine)
        elif kind == "prep":
            from . import prep
            if not prep.stories():
                prep.build_stories(self.engine, cfg)
            prep.build_prep(job_id, self.engine, cfg, interview_id=payload.get("interview_id"))
        elif kind == "followup":
            from . import followup
            job = db.job(job_id)
            if job and job["status"] == "applied" and not job.get("outcome"):
                followup.draft(job_id, self.engine, cfg)
        elif kind == "equity":
            from . import equity
            company = payload.get("company") or (db.job(job_id) or {}).get("company")
            if company:
                equity.refresh(company, cfg, self.engine)
        elif kind == "radar":
            from . import radar
            radar.poll(cfg, self.engine)
        else:
            raise ValueError(f"unknown task kind {kind!r}")

    def _verify_without_model(self, job_id: int) -> None:
        """The model check kept failing: keep the rule checks and move on. check_packet adds a blocking
        "fact-check could not run" flag, so the packet reaches the person but cannot be approved on its own."""
        packet = db.latest_packet(job_id)
        truth.check_packet(packet["id"], None, self.cfg)
        db.enqueue("render", job_id, priority=500)
