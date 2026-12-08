"""Prefill sessions: what Headstart planned for a form and what happened, never the values it typed.

One row per press of Prefill. Outcomes, in order of a session's life:
  opening         the browser is starting (set by the dashboard before the window opens)
  waiting         the plan is showing in the browser, waiting for the person to press Fill
  blocked         stopped before typing: sign-in wall, CAPTCHA, wrong destination, approval changed, no browser
  nothing_filled  no form, cancelled, closed, or every field was the person's to answer
  partial         something was written, but a field did not take or a required question is still open
  filled          every planned field was written and read back; the person still reviews and submits
`suggested_at` is set when the site later showed what looks like a confirmation. That is a suggestion for the
person to confirm in Headstart; it never marks the application as submitted.
"""
from __future__ import annotations

from .. import db
from ..util import now_iso

OPEN = ("opening", "waiting")


def start(job_id: int, packet_id: int, revision: str, destination: str, answers: bool, files: bool) -> int:
    from .filler import _host, policy_for
    scope = policy_for(destination, files, answers)["scope"]
    return db.insert("prefill_runs", {"job_id": job_id, "packet_id": packet_id, "revision": revision,
                                      "host": _host(destination), "scope": scope, "files": 1 if files else 0,
                                      "outcome": "opening", "started_at": now_iso()})


def update(run_id: int, **fields) -> None:
    db.update("prefill_runs", run_id, fields)


def finish(run_id: int, outcome: str, detail: str = "", plan: dict | None = None, counts: dict | None = None) -> None:
    fields = {"outcome": outcome, "detail": (detail or "")[:400] or None, "finished_at": now_iso()}
    if plan is not None:
        fields["plan"] = plan
    if counts is not None:
        fields["counts"] = counts
    db.update("prefill_runs", run_id, fields)


def suggest(run_id: int) -> None:
    db.update("prefill_runs", run_id, {"suggested_at": now_iso()})


def latest(job_id: int) -> dict | None:
    return db.q1("SELECT * FROM prefill_runs WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,))


def suggested(job_id: int) -> bool:
    """The latest session saw a confirmation-looking page and the role is not yet confirmed as submitted."""
    r = latest(job_id)
    return bool(r and r.get("suggested_at"))


def message(run: dict | None, busy: bool) -> tuple[str, str]:
    """The apply kit's one line about the last session, and its tone (good / bad / "" for neutral)."""
    if not run:
        return "", ""
    c = run.get("counts") or {}
    n, left = c.get("filled", 0), c.get("left", 0)
    o = run["outcome"]
    if o in OPEN and not busy:
        return ("The last prefill window closed without a result. Nothing is recorded as filled.", "")
    if o == "opening":
        return ("Opening the form in a browser on the Headstart computer…", "")
    if o == "waiting":
        return ("The form is open on the Headstart computer. Check Headstart's plan in that window and press "
                "Fill these fields, or Cancel.", "")
    detail = (run.get("detail") or "").rstrip(".")
    if o == "blocked":
        return (f"Prefill stopped before typing: {detail}. Nothing was typed. Use the files and answers in this kit.", "bad")
    if o == "nothing_filled":
        return (f"Nothing was filled{': ' + detail if detail else ''}. Use the files and answers in this kit.", "")
    fields = f"{n} field{'s' if n != 1 else ''}"
    if o == "partial":
        failed = c.get("failed", 0)
        more = f", {failed} did not take" if failed else ""
        return (f"{fields} filled{more}, {left} left for you. Review the form before submitting.", "")
    return (f"{fields} filled. Review every field in that window, then submit it yourself.", "good")
