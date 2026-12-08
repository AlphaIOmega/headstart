"""B: alert delivery through the SQLite outbox.

An HTTP transport stub stands in for ntfy. Proven here: one row per logical event however many producers ask
(threads included); a transient failure is retried with backoff and then succeeds; a Retry-After hint is used;
a permanent rejection stops at once; a timeout after sending is retried and flagged as a possible duplicate;
retries are bounded; a crash mid-delivery is reclaimed after the lease; a disabled phone is recorded, never sent
later; and a slow provider never blocks the caller that queued the alert.
"""
import threading
import time
from datetime import datetime, timezone

import httpx
import pytest

from headstart import db, notify, pipeline
from headstart.util import iso_in, now_iso

from conftest import pushes

DESC = "Run technical discovery and demos. Remote anywhere in the United States."


class Stub:
    """Plays ntfy: each call takes the next scripted reply (an int status, a (status, headers) pair, or an
    exception), and repeats the last one when the script runs out."""

    def __init__(self, *script, delay=0.0):
        self.script, self.calls, self.delay = list(script), [], delay

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append(json)
        if self.delay:
            time.sleep(self.delay)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        status, hdrs = step if isinstance(step, tuple) else (step, {})
        return httpx.Response(status, headers=hdrs, request=httpx.Request("POST", url))


@pytest.fixture()
def phone(cfg, monkeypatch):
    cfg["notify"]["ntfy"]["topic"] = "test-topic"

    def use(*script, delay=0.0):
        stub = Stub(*script, delay=delay)
        monkeypatch.setattr(notify.httpx, "post", stub)
        return stub
    return use


def due_now(oid):
    db.x("UPDATE outbox SET due_at=? WHERE id=?", (now_iso(), oid))


def row(oid):
    return db.q1("SELECT * FROM outbox WHERE id=?", (oid,))


def test_one_logical_event_is_queued_once_even_from_many_threads(cfg, phone):
    phone(200)
    job_id = pipeline.add_manual(cfg, "https://example.com/1", "Acme", "Solutions Engineer", "Remote - US", DESC)
    db.x("UPDATE jobs SET notified_at=NULL WHERE id=?", (job_id,))
    db.x("DELETE FROM outbox")
    db.x("DELETE FROM notifications")
    ids = []
    barrier = threading.Barrier(8)

    def produce():
        barrier.wait()
        ids.append(notify.enqueue(cfg, "found:test", "t", "m", kind="found", job_id=job_id))
    threads = [threading.Thread(target=produce) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len([i for i in ids if i]) == 1
    assert db.scalar("SELECT COUNT(*) FROM outbox WHERE key='found:test'") == 1
    assert len(pushes("found")) == 1


def test_a_packet_alert_is_keyed_by_packet_and_a_found_alert_by_job(cfg, phone):
    phone(200)
    job = {"id": 7, "title": "SE", "company": "Acme", "fit_score": 80}
    assert notify.packet_ready(job, cfg, packet_id=40) is True
    assert notify.packet_ready(job, cfg, packet_id=40) is False          # same packet event: not again
    assert notify.packet_ready(job, cfg, packet_id=41) is True           # a new version is a new event
    assert {r["key"] for r in db.q("SELECT key FROM outbox")} == {"ready:packet:40", "ready:packet:41"}


def test_queueing_never_waits_for_the_provider(cfg, phone):
    stub = phone(200, delay=2.0)
    t = time.monotonic()
    assert notify.send(cfg, "Title", "Body", kind="found", key="found:slow") is True
    assert time.monotonic() - t < 0.5 and stub.calls == []                # queued, not sent, by the caller
    assert row(db.scalar("SELECT id FROM outbox WHERE key='found:slow'"))["status"] == "queued"


def test_a_transient_failure_is_retried_with_backoff_then_succeeds(cfg, phone):
    stub = phone(503, 200)
    oid = notify.enqueue(cfg, "k1", "Title", "Body", kind="found")
    assert notify.deliver_due(cfg) == {"queued": 1}
    r = row(oid)
    wait = (datetime.fromisoformat(r["due_at"]) - datetime.now(timezone.utc)).total_seconds()
    assert r["status"] == "queued" and r["attempts"] == 1 and 15 <= wait <= 40 and r["error_class"] == "transient"
    assert notify.deliver_due(cfg) == {}                                  # not due yet: nothing is sent early
    due_now(oid)
    assert notify.deliver_due(cfg) == {"sent": 1}
    r = row(oid)
    assert r["status"] == "sent" and r["sent_at"] and r["attempts"] == 2 and len(stub.calls) == 2
    hist = db.q1("SELECT * FROM notifications WHERE id=?", (r["notification_id"],))
    assert hist["state"] == "sent" and hist["delivered"] == 1 and hist["sent_at"] == r["sent_at"]


def test_the_providers_retry_hint_is_used(cfg, phone):
    phone((429, {"retry-after": "120"}))
    oid = notify.enqueue(cfg, "k2", "Title", "Body")
    notify.deliver_due(cfg)
    wait = (datetime.fromisoformat(row(oid)["due_at"]) - datetime.now(timezone.utc)).total_seconds()
    assert 115 <= wait <= 121


def test_a_permanent_rejection_stops_at_once(cfg, phone):
    stub = phone(403)
    oid = notify.enqueue(cfg, "k3", "Title", "Body")
    assert notify.deliver_due(cfg) == {"failed": 1}
    r = row(oid)
    assert r["status"] == "failed" and r["error_class"] == "rejected" and "topic and token" in r["last_error"]
    due_now(oid)
    assert notify.deliver_due(cfg) == {} and len(stub.calls) == 1
    assert notify.outbox_health()["failed"] == 1


def test_a_timeout_after_sending_is_retried_and_marked_as_a_possible_duplicate(cfg, phone):
    phone(httpx.ReadTimeout("no reply"), 200)
    oid = notify.enqueue(cfg, "k4", "Title", "Body")
    notify.deliver_due(cfg)
    assert row(oid)["error_class"] == "ambiguous" and "may have arrived" in row(oid)["last_error"]
    due_now(oid)
    notify.deliver_due(cfg)
    hist = db.q1("SELECT * FROM notifications WHERE id=?", (row(oid)["notification_id"],))
    assert row(oid)["status"] == "sent" and "may have arrived twice" in hist["error"]


def test_retries_are_bounded(cfg, phone):
    stub = phone(httpx.ConnectError("down"))
    oid = notify.enqueue(cfg, "k5", "Title", "Body")
    for _ in range(notify.MAX_ATTEMPTS + 3):
        due_now(oid)
        notify.deliver_due(cfg)
    r = row(oid)
    assert r["status"] == "failed" and r["attempts"] == notify.MAX_ATTEMPTS and len(stub.calls) == notify.MAX_ATTEMPTS
    assert "gave up after 6 tries" in r["last_error"]


def test_a_crash_mid_delivery_is_picked_up_after_the_lease(cfg, phone):
    stub = phone(200)
    oid = notify.enqueue(cfg, "k6", "Title", "Body")
    assert notify._claim(oid, "dead-host:1")                              # claimed, then the process died
    assert notify.deliver_due(cfg, owner="new:2") == {}                   # still leased: left alone
    past = iso_in(minutes=-0.1)
    db.x("UPDATE outbox SET lease_until=? WHERE id=?", (past, oid))
    assert notify.deliver_due(cfg, owner="new:2") == {"sent": 1}
    r = row(oid)
    assert r["status"] == "sent" and r["attempts"] == 2 and len(stub.calls) == 1
    # the dead process cannot overwrite the result if it wakes up
    notify._settle(dict(r, owner="dead-host:1"), "dead-host:1", {"status": "failed"}, {})
    assert row(oid)["status"] == "sent"


def test_a_phone_that_is_off_is_recorded_and_never_sent_later(cfg, phone):
    stub = phone(200)
    cfg["notify"]["ntfy"]["topic"] = ""
    assert notify.send(cfg, "Title", "Body", key="k7") is False
    assert db.q1("SELECT status FROM outbox WHERE key='k7'")["status"] == "disabled"
    cfg["notify"]["ntfy"]["topic"] = "test-topic"                         # switching the phone on later…
    assert notify.deliver_due(cfg) == {} and stub.calls == []             # …does not replay old alerts


def test_the_notification_test_is_delivered_right_away(cfg, phone):
    stub = phone(200)
    assert notify.notify_test(cfg) is True and len(stub.calls) == 1
    phone(401)
    assert notify.notify_test(cfg) is False


def test_an_upgrade_keeps_old_history_and_replays_nothing(cfg, phone):
    stub = phone(200)
    db.insert("notifications", {"ts": now_iso(), "kind": "found", "title": "old", "message": "m", "priority": 3,
                                "delivered": 1})
    db.init(cfg.db_path)                                                  # the migration runs again
    assert notify.deliver_due(cfg) == {} and stub.calls == []
    assert db.q1("SELECT * FROM notifications WHERE title='old'")["delivered"] == 1


def test_the_delivery_loop_sends_in_the_background(cfg, phone):
    stub = phone(200)
    d = notify.Deliverer(cfg)
    d.start()
    try:
        notify.send(cfg, "Title", "Body", key="k8")
        for _ in range(60):
            if stub.calls:
                break
            time.sleep(0.1)
    finally:
        d.stop()
    assert len(stub.calls) == 1
    for _ in range(20):
        if db.q1("SELECT status FROM outbox WHERE key='k8'")["status"] == "sent":
            break
        time.sleep(0.05)
    assert db.q1("SELECT status FROM outbox WHERE key='k8'")["status"] == "sent"
