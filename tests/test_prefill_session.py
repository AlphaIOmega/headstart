"""A2 end to end: a whole prefill session through prefill_job, in a real (headless) browser.

The employer site is served by request routing inside the browser, so nothing leaves the machine. A small script
on each fixture page plays the person: it presses Fill (or Cancel) on Headstart's plan, and on the confirmation
case it "submits" by moving to a thank-you page itself. The session record, the activity log and the job status
are then checked: outcome and counts are honest, a zero-fill session is never "filled", a thank-you page is
only a suggestion, and no typed value is stored anywhere.
"""
import json

import pytest
from fastapi.testclient import TestClient

from headstart import approval, db, pipeline
from headstart.apply import filler, runs
from headstart.llm import MockEngine
from headstart.web.app import make_app
from headstart.worker import Worker

from helpers import approve

DESC = "Run technical discovery and demos. Remote anywhere in the United States."
URL = "https://boards.greenhouse.io/acme/jobs/1"

PERSON = """<script>
  window.__choice = %(choice)s;
  new MutationObserver(() => {
    const b = document.getElementById('headstart-banner');
    if (!b || b.dataset.played) return;
    const btn = [...b.querySelectorAll('button')].find(x => x.textContent === window.__choice);
    if (btn) { b.dataset.played = '1'; setTimeout(() => btn.click(), 50); }
  }).observe(document.documentElement, {childList: true, subtree: true});
  %(after)s
</script>"""
SUBMIT_AFTER_FILL = """setInterval(() => {
    const e = document.getElementById('email');
    if (e && e.value && !window.__went) { window.__went = 1; location.href = '/acme/jobs/1/confirmation'; }
  }, 200);"""
FORM = """<form onsubmit='return false'>
  <label for='first_name'>First Name*</label><input id='first_name'>
  <label for='last_name'>Last Name*</label><input id='last_name'>
  <label for='email'>Email*</label><input id='email'>
  <label for='phone'>Phone*</label><input id='phone'>
  <label for='resume'>Resume/CV*</label><input id='resume' type='file'>
  <label><input type='checkbox' id='agree'> I agree to the privacy policy*</label>
  <button type='submit'>Submit application</button></form>"""


def person(choice="Fill these fields", after=""):
    return PERSON % {"choice": json.dumps(choice), "after": after}


@pytest.fixture()
def approved(cfg):
    job_id = pipeline.add_manual(cfg, URL, "Acme", "Solutions Engineer", "Remote - US", DESC)
    Worker(cfg, engine=MockEngine(cfg)).drain()
    assert approve(TestClient(make_app(cfg), follow_redirects=False), cfg, job_id).status_code == 303
    cfg["apply"]["keep_open_minutes"] = 0.05             # 3 seconds of watching after the fill, then the test ends
    return job_id


@pytest.fixture()
def site(monkeypatch):
    """Serve `pages` (URL prefix → HTML) to the prefill browser, headless, with no network."""
    import playwright.sync_api
    real = playwright.sync_api.sync_playwright
    pages: dict = {}
    seen = {}

    class Headless:
        def __enter__(self):
            self.cm = real()
            self.pw = self.cm.__enter__()
            return self

        def __exit__(self, *a):
            return self.cm.__exit__(*a)

        @property
        def chromium(self):
            return self

        def launch_persistent_context(self, path, **kw):
            if pages.get("_fail_launch"):
                raise RuntimeError("no browser here")
            kw["headless"] = True
            kw.pop("no_viewport", None)
            ctx = self.pw.chromium.launch_persistent_context(path, **kw)

            def handler(route):
                url = route.request.url
                hit = next((body for prefix, body in pages.items() if url.startswith(prefix)), None)
                if hit is None:
                    return route.fulfill(status=404, body="")
                return route.fulfill(status=200, content_type="text/html", body=hit)
            ctx.route("**/*", handler)
            seen["ctx"] = ctx
            return ctx

    try:
        with real() as pw:
            pw.chromium.launch().close()
    except Exception as e:
        pytest.skip(f"Chromium unavailable: {e}")
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: Headless())
    return pages


def start(job_id, cfg, files=False, answers=False):
    p = db.latest_packet(job_id)
    auth = approval.authorize(job_id, cfg)
    run_id = runs.start(job_id, p["id"], auth["snapshot"]["revision"], auth["snapshot"]["destination"], answers, files)
    report = filler.prefill_job(job_id, cfg, files=files, answers=answers,
                                revision=auth["snapshot"]["revision"], run_id=run_id)
    return report, db.q1("SELECT * FROM prefill_runs WHERE id=?", (run_id,))


def stored_nowhere(cfg, job_id, run, caplog):
    profile = filler.build_data(db.job(job_id), db.latest_packet(job_id), cfg)
    blob = json.dumps(run, default=str) + json.dumps(db.events(job_id), default=str) + caplog.text
    for k in ("email", "phone", "first_name", "last_name"):
        assert profile[k] and profile[k] not in blob, k


def test_a_whole_session_fills_on_the_persons_word_and_records_counts_only(cfg, approved, site, caplog):
    site[URL] = FORM + person()
    report, run = start(approved, cfg, files=True)
    assert report.outcome == "filled" and set(report.filled) >= {"first name", "last name", "email", "phone", "resume"}
    assert report.uploaded == ["resume"]
    assert run["outcome"] == "filled" and run["counts"]["filled"] == 5 and run["counts"]["uploaded"] == 1
    assert run["files"] == 1 and run["scope"] == "contact" and run["host"] == "boards.greenhouse.io"
    steps = {s["field"]: s for s in run["plan"]["steps"]}
    assert steps["I agree to the privacy policy"]["action"] == "leave"
    assert steps["Email"] == {"field": "Email", "meaning": "email", "action": "type", "reason": "", "required": True}
    assert db.job(approved)["status"] == "filled"
    stored_nowhere(cfg, approved, run, caplog)


def test_without_the_file_yes_nothing_is_attached(cfg, approved, site):
    site[URL] = FORM + person()
    report, run = start(approved, cfg, files=False)
    assert report.uploaded == [] and run["counts"]["uploaded"] == 0 and "Attach your resume" in report.yours


def test_cancelling_the_plan_types_nothing_and_is_not_a_fill(cfg, approved, site):
    site[URL] = FORM + person("Cancel")
    report, run = start(approved, cfg)
    assert report.filled == [] and run["outcome"] == "nothing_filled" and "cancelled" in run["detail"]
    assert db.job(approved)["status"] == "approved"


def test_a_page_with_no_form_ends_as_nothing_filled(cfg, approved, site):
    site[URL] = "<h1>Solutions Engineer</h1><p>Read about the role.</p>" + person("Close")
    report, run = start(approved, cfg)
    assert run["outcome"] == "nothing_filled" and "could not find an application form" in run["detail"]
    assert db.job(approved)["status"] == "approved"


def test_a_sign_in_wall_is_recorded_as_blocked(cfg, approved, site):
    site[URL] = ("<form><label for='u'>Email</label><input id='u'><label for='p'>Password</label>"
                 "<input id='p' type='password'><button>Sign in</button></form>")
    report, run = start(approved, cfg)
    assert run["outcome"] == "blocked" and "sign in" in run["detail"] and report.filled == []
    assert db.job(approved)["status"] == "approved"


def test_a_missing_browser_is_blocked_with_a_way_forward(cfg, approved, site):
    site["_fail_launch"] = True
    assert start(approved, cfg)[0] is None
    run = runs.latest(approved)
    assert run["outcome"] == "blocked" and "headstart doctor" in run["detail"]
    text, tone = runs.message(run, busy=False)
    assert "Nothing was typed" in text and "files and answers in this kit" in text and tone == "bad"


def test_a_thank_you_page_is_only_a_suggestion(cfg, approved, site):
    site[URL + "/confirmation"] = "<h1>Thank you for applying!</h1>"
    site[URL] = FORM + person(after=SUBMIT_AFTER_FILL)
    cfg["apply"]["keep_open_minutes"] = 0.1
    report, run = start(approved, cfg)
    assert run["suggested_at"] and run["outcome"] in ("filled", "partial")
    job = db.job(approved)
    assert job["status"] == "filled" and not job.get("applied_at")                 # not recorded as submitted
    assert db.events(approved)[-1]["kind"] == "confirmation_suggested"
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert "the site appears to show a confirmation: confirm submitted" in c.get("/today").text
    kit = c.get(f"/job/{approved}/apply").text
    assert "The site appears to show a confirmation" in kit and "Confirm submitted" in kit
    assert c.post(f"/job/{approved}/submitted").status_code == 303
    assert db.job(approved)["status"] == "applied" and db.events(approved)[-1]["kind"] == "confirmed_applied"


def test_an_approval_change_while_the_plan_waits_stops_before_typing(cfg, approved, site):
    import yaml
    calls = {"n": 0}
    real_wait = filler.wait_for_go

    def wait_then_edit(page, seconds):
        answer = real_wait(page, seconds)
        path = cfg.path("profile")
        prof = yaml.safe_load(path.read_text())
        prof["identity"]["email"] = "changed@example.com"
        path.write_text(yaml.safe_dump(prof, sort_keys=False))
        calls["n"] += 1
        return answer
    site[URL] = FORM + person()
    import pytest as _p
    mp = _p.MonkeyPatch()
    mp.setattr(filler, "wait_for_go", wait_then_edit)
    try:
        report, run = start(approved, cfg)
    finally:
        mp.undo()
    assert calls["n"] == 1 and report.filled == [] and run["outcome"] == "blocked"
    assert "stopped before typing" in run["detail"]
