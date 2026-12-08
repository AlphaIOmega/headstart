"""B: durable task claims and restart recovery.

A "restart" here is what a crash leaves: rows still marked running by a process that no longer exists, or a
stage result saved with its next step never queued. Proven: claims are exclusive across processes; a lost owner
cannot overwrite its successor's result; dead work comes back, and gives up with a reason after repeated
interruptions; a restart between ingest and triage, between a draft and its fact check, and between the fact
check and the files all end with the role ready, without a duplicate version; the queue's age and stuck roles
are visible, and the dashboard's recover button moves them on.
"""
import threading

from fastapi.testclient import TestClient

from headstart import db, pipeline
from headstart.llm import MockEngine
from headstart.util import iso_in
from headstart.web.app import make_app
from headstart.worker import Worker

DESC = "Run technical discovery and demos. Remote anywhere in the United States."
DEAD = "some-other-host:999999"


def new_job(cfg, n=1):
    return pipeline.add_manual(cfg, f"https://example.com/{n}", f"Acme {n}", "Solutions Engineer", "Remote - US", DESC)


def crash(task_id, owner=DEAD, expired=True):
    """Leave a task as a dead process would: running, owned, lease run out (or not)."""
    db.x("UPDATE tasks SET status='running', owner=?, lease_until=?, attempts=attempts+1 WHERE id=?",
         (owner, iso_in(minutes=-1 if expired else 10), task_id))


def test_a_claim_is_exclusive_even_when_processes_race(cfg):
    for n in range(10):
        db.enqueue("intel", None, payload={"company": f"C{n}"}, dedupe=False)
    got, barrier = [], threading.Barrier(6)

    def claim(i):
        barrier.wait()
        while (t := db.claim_task(kinds=("intel",), owner=f"p{i}")):
            got.append(t["id"])
    threads = [threading.Thread(target=claim, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(got) == sorted(set(got)) and len(got) == 10


def test_a_process_whose_lease_was_taken_over_cannot_overwrite_the_result(cfg):
    tid = db.enqueue("intel", None, payload={"company": "C"}, dedupe=False)
    old = db.claim_task(kinds=("intel",), owner="old:1")
    crash(tid, owner="old:1")
    assert db.reconcile_tasks() == {"requeued": 1, "failed": 0}
    new = db.claim_task(kinds=("intel",), owner="new:2")
    assert new["id"] == old["id"]
    assert db.finish_task(tid, error="late failure", owner="old:1") is False      # the old run is ignored
    assert db.finish_task(tid, owner="new:2") is True
    assert db.q1("SELECT status, error FROM tasks WHERE id=?", (tid,)) == {"status": "done", "error": None}


def test_live_work_is_left_alone_and_dead_work_comes_back(cfg):
    a = db.enqueue("intel", None, payload={"company": "A"}, dedupe=False)
    b = db.enqueue("intel", None, payload={"company": "B"}, dedupe=False)
    crash(a, expired=False)                         # another process, still holding its lease
    crash(b)                                        # lease ran out
    assert db.reconcile_tasks() == {"requeued": 1, "failed": 0}
    assert db.q1("SELECT status FROM tasks WHERE id=?", (a,))["status"] == "running"
    row = db.q1("SELECT status, owner, error FROM tasks WHERE id=?", (b,))
    assert row["status"] == "queued" and row["owner"] is None and "interrupted" in row["error"]


def test_a_dead_process_on_this_computer_is_noticed_before_its_lease_ends(cfg):
    import socket
    tid = db.enqueue("intel", None, payload={"company": "A"}, dedupe=False)
    crash(tid, owner=f"{socket.gethostname()}:999999", expired=False)
    assert db.reconcile_tasks()["requeued"] == 1


def test_work_from_before_leases_is_picked_up(cfg):
    tid = db.enqueue("intel", None, payload={"company": "A"}, dedupe=False)
    db.x("UPDATE tasks SET status='running', owner=NULL, lease_until=NULL WHERE id=?", (tid,))
    assert db.reconcile_tasks()["requeued"] == 1


def test_repeated_interruptions_give_up_with_a_reason(cfg):
    tid = db.enqueue("intel", None, payload={"company": "A"}, dedupe=False)
    for _ in range(db.MAX_INTERRUPTIONS):
        crash(tid)
        db.reconcile_tasks()
    row = db.q1("SELECT status, error FROM tasks WHERE id=?", (tid,))
    assert row["status"] == "failed" and "interrupted 3 times" in row["error"]


def test_a_restart_between_ingest_and_triage_still_reaches_ready(cfg):
    job_id = new_job(cfg)
    db.x("DELETE FROM tasks")                                      # stopped after the role was saved
    db.update("jobs", job_id, {"stage": "triage"})
    w = Worker(cfg, engine=MockEngine(cfg))
    assert pipeline.reconcile(cfg) == 1
    w.drain()
    assert db.job(job_id)["status"] == "ready"
    assert db.events(job_id)[0]["kind"] in ("discovered", "recovered") or any(
        e["kind"] == "recovered" for e in db.events(job_id))


def test_a_crash_after_the_draft_is_saved_does_not_draft_a_second_version(cfg):
    job_id = new_job(cfg)
    w = Worker(cfg, engine=MockEngine(cfg))
    while w.run_one(exclude=("draft",)):
        pass
    draft = db.q1("SELECT * FROM tasks WHERE kind='draft' AND job_id=?", (job_id,))
    # the draft task ran far enough to save its packet, then the process died before queueing the check
    t = db.claim_task(kinds=("draft",), owner=DEAD)
    from headstart import tailor
    tailor.draft_packet(job_id, MockEngine(cfg), cfg, task_id=t["id"])
    crash(draft["id"])
    assert db.reconcile_tasks()["requeued"] == 1
    w.drain()
    assert [p["version"] for p in db.packets(job_id)] == [1]
    assert db.job(job_id)["status"] == "ready" and db.latest_packet(job_id)["files"]


def test_a_restart_between_the_draft_and_its_fact_check_queues_the_check(cfg):
    job_id = new_job(cfg)
    w = Worker(cfg, engine=MockEngine(cfg))
    while w.run_one(exclude=("verify",)):
        pass
    db.x("DELETE FROM tasks WHERE kind='verify'")                  # the check was never queued
    assert db.latest_packet(job_id)["truth"] is None
    assert [j["id"] for j in pipeline.stuck(minutes=0)] == [job_id]
    assert pipeline.reconcile(cfg) == 1
    w.drain()
    assert db.job(job_id)["status"] == "ready" and [p["version"] for p in db.packets(job_id)] == [1]


def test_a_restart_between_the_check_and_the_files_queues_the_files(cfg):
    job_id = new_job(cfg)
    w = Worker(cfg, engine=MockEngine(cfg))
    while w.run_one(exclude=("render",)):
        pass
    db.x("DELETE FROM tasks WHERE kind='render'")
    assert db.latest_packet(job_id)["truth"] is not None and db.job(job_id)["status"] != "ready"
    assert pipeline.reconcile(cfg) == 1
    assert pipeline.reconcile(cfg) == 0                            # idempotent: one render queued, not two
    w.drain()
    assert db.job(job_id)["status"] == "ready"


def test_the_worker_start_runs_the_recovery(cfg):
    job_id = new_job(cfg)
    tid = db.q1("SELECT id FROM tasks WHERE job_id=?", (job_id,))["id"]
    crash(tid)
    w = Worker(cfg, engine=MockEngine(cfg))
    w.start()
    try:
        for _ in range(200):
            if db.job(job_id)["status"] == "ready":
                break
            threading.Event().wait(0.05)
    finally:
        w.stop()
    assert db.job(job_id)["status"] == "ready"


def test_the_system_page_shows_queue_age_and_recovers_stuck_roles(cfg):
    job_id = new_job(cfg)
    w = Worker(cfg, engine=MockEngine(cfg))
    while w.run_one(exclude=("verify",)):
        pass
    db.x("DELETE FROM tasks WHERE kind='verify'")
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert "Nothing stuck" in c.get("/system").text                 # idle for minutes is not stuck yet
    hour_ago = iso_in(minutes=-60)
    db.x("UPDATE tasks SET created_at=?, started_at=?, finished_at=? WHERE job_id=?", (hour_ago,) * 3 + (job_id,))
    page = c.get("/system").text
    assert "Work queue" in page and "AI steps waiting" in page and "nothing queued for it" in page
    assert "Pick up stuck work" in page and f'href="/job/{job_id}"' in page
    assert c.post("/system/recover").status_code == 303
    assert db.q1("SELECT 1 FROM tasks WHERE kind='verify' AND status='queued'")
    w.drain()
    assert db.job(job_id)["status"] == "ready" and "Nothing stuck" in c.get("/system").text


def test_windows_never_signals_a_process_to_see_if_it_is_alive(monkeypatch):
    """os.kill(pid, 0) only asks on Unix; on Windows signal 0 is CTRL_C_EVENT and would interrupt the process."""
    import os
    import socket
    import sys
    import types
    asked = []
    fake = types.ModuleType("headstart.desktop.winapi")
    fake.process_state = lambda pid: asked.append(pid) or "gone"
    monkeypatch.setitem(sys.modules, "headstart.desktop.winapi", fake)
    import headstart.desktop
    monkeypatch.setattr(headstart.desktop, "winapi", fake, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "kill", lambda *a: (_ for _ in ()).throw(AssertionError("os.kill on Windows")))
    assert db._owner_dead(f"{socket.gethostname()}:4242") is True and asked == [4242]
    fake.process_state = lambda pid: "unknown"                     # someone else's process: leave it be
    assert db._owner_dead(f"{socket.gethostname()}:4242") is False
