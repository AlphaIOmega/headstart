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
        self.deliverer: notify.Deliverer | None = None
        self.owner = db.process_owner()

    # ---- lifecycle ----

    def start(self) -> None:
        # Restart reconciliation: work a dead process left running goes back in the queue, and any stage whose
        # result was saved but whose next step was never queued gets that step now.
        got = db.reconcile_tasks()
        fixed = pipeline.reconcile(self.cfg)
        if got["requeued"] or got["failed"] or fixed:
            log.info("restart recovery: %d task(s) picked up again, %d given up, %d stage(s) re-scheduled",
                     got["requeued"], got["failed"], fixed)
        lanes = [("hs-fast", {"exclude": db.LLM_KINDS})]
        lanes += [(f"hs-ai-{i + 1}", {"kinds": db.LLM_KINDS}) for i in range(int(self.cfg["ai"].get("workers", 2)))]
        for name, sel in lanes:
            t = threading.Thread(target=self._loop, args=(sel,), name=name, daemon=True)
            t.start()
            self._threads.append(t)
        t = threading.Thread(target=self._keeper, name="hs-lease", daemon=True)
        t.start()
        self._threads.append(t)
        # Alerts go out on a lane of their own, so a slow ntfy never holds up scoring, drafting or the page.
        self.deliverer = notify.Deliverer(self.cfg)
        self.deliverer.start()
        log.info("worker lanes started: %s, hs-notify", ", ".join(n for n, _ in lanes))

    def stop(self) -> None:
        self._stop.set()
        if self.deliverer:
            self.deliverer.stop()

    def _keeper(self) -> None:
        """Every minute: renew this process's leases, and recover work other (dead) processes left behind."""
        while not self._stop.wait(60.0):
            try:
                db.renew_leases(self.owner)
                if db.reconcile_tasks()["requeued"]:
                    pipeline.reconcile(self.cfg)
            except Exception:
                log.exception("lease keeper error")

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
        task = db.claim_task(kinds=kinds, exclude=exclude, owner=self.owner)
        if not task:
            return False
        kind, job_id = task["kind"], task.get("job_id")
        payload = task.get("payload") or {}
        own = self.owner
        try:
            self._dispatch(kind, job_id, payload, task["attempts"], task_id=task["id"])
            if not db.finish_task(task["id"], owner=own):
                log.warning("%s for job %s finished after its lease was taken over; the other run's result stands",
                            kind, job_id)
            if kind in db.LLM_KINDS:
                pipeline.mark_engine_up()
        except EngineUnavailable as e:
            until = pipeline.mark_engine_down(self.cfg, str(e), 15, "engine")
            db.finish_task(task["id"], error=str(e)[:300], retry_at=until, count_attempt=False, owner=own)
            log.error("AI engine unavailable: %s", e)
        except LimitReached as e:
            # Headstart's own daily caps reset at midnight; a provider's limit has no known reset, so try in 30 minutes.
            until = pipeline.mark_engine_down(self.cfg, f"Usage limit reached ({e}).", 30, "limit",
                                              until=getattr(e, "resets_at", None))
            db.finish_task(task["id"], error=str(e)[:300], retry_at=until, count_attempt=False, owner=own)
            log.warning("usage limit: %s", e)
        except Exception as e:
            retryable = isinstance(e, EngineError) or kind == "triage"
            if retryable and task["attempts"] < MAX_ATTEMPTS:
                db.finish_task(task["id"], error=str(e)[:300], retry_at=iso_in(minutes=2 * task["attempts"]), owner=own)
                log.warning("%s for job %s failed (attempt %d), will retry: %s", kind, job_id, task["attempts"], e)
            elif kind == "verify" and isinstance(e, EngineError):
                self._verify_without_model(job_id, payload.get("packet_id"))
                db.finish_task(task["id"], error=f"model check skipped: {e}"[:300], owner=own)
            else:
                log.exception("%s for job %s failed", kind, job_id)
                db.finish_task(task["id"], error=str(e)[:300], owner=own)
                if job_id:
                    db.update("jobs", job_id, {"stage": "error", "error": f"{kind}: {e}"[:300]})
                    db.event(job_id, "error", f"{kind}: {e}"[:200])
        return True

    def _dispatch(self, kind: str, job_id: int, payload: dict, attempt: int, task_id: int | None = None) -> None:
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
            # A draft this same task already saved (the process stopped before the task was closed) is reused,
            # never drafted again as a second version.
            packet_id = db.scalar("SELECT id FROM packets WHERE task_id=?", (task_id,)) if task_id else None
            if not packet_id:
                db.set_stage(job_id, "drafting")
                packet_id = tailor.draft_packet(job_id, self.engine, cfg, notes=payload.get("notes", ""),
                                                task_id=task_id)
            db.set_stage(job_id, "checking facts")
            db.enqueue("verify", job_id, priority=(db.job(job_id).get("priority") or 0) + 6,
                       payload={"packet_id": packet_id}, key=f"packet:{packet_id}")
        elif kind == "verify":
            packet = db.packet(payload["packet_id"]) if payload.get("packet_id") else db.latest_packet(job_id)
            if not packet:
                return
            truth.check_packet(packet["id"], self.engine, cfg)
            self._after_verify(job_id, packet["id"])
        elif kind == "render":
            if payload.get("packet_id") and not pipeline.is_latest(job_id, payload["packet_id"]):
                db.event(job_id, "stale_result", "files for an older version were not published")
                return
            db.set_stage(job_id, "rendering")
            pipeline.finish_packet(job_id, cfg, packet_id=payload.get("packet_id"))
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

    def _after_verify(self, job_id: int, packet_id: int) -> None:
        """A finished check is kept on its own version. Only the latest version goes on to files, the ready
        state and the push: a check that finishes late for an older version publishes nothing."""
        if pipeline.is_latest(job_id, packet_id):
            db.enqueue("render", job_id, priority=500, payload={"packet_id": packet_id}, key=f"packet:{packet_id}")
        else:
            db.event(job_id, "stale_result", "a fact check for an older version finished; it was kept, not published")

    def _verify_without_model(self, job_id: int, packet_id: int | None = None) -> None:
        """The model check kept failing: keep the rule checks and move on. check_packet adds a blocking
        "fact-check could not run" flag, so the packet reaches the person but cannot be approved on its own."""
        packet = db.packet(packet_id) if packet_id else db.latest_packet(job_id)
        if not packet:
            return
        truth.check_packet(packet["id"], None, self.cfg)
        self._after_verify(job_id, packet["id"])
