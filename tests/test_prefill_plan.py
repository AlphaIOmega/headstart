"""A2: prefill plans first, writes only the plan, and reports honestly.

Each fixture form is served locally (file pages or routed URLs, nothing leaves the machine). For every case the
test asserts which candidate fields were written, whether files were transferred, the session outcome, and that
the automation never submitted, ticked a consent box or typed into a credential field.
"""
import json
from pathlib import Path

import pytest

from headstart.apply import filler

FORM = Path(__file__).parent / "fixtures" / "form.html"
APP = """<form id='application' onsubmit='window.__submitted = true; return false;'>
  <label for='first_name'>First Name*</label><input id='first_name' type='text'>
  <label for='last_name'>Last Name*</label><input id='last_name' type='text'>
  <label for='email'>Email*</label><input id='email' type='text'>
  <label for='phone'>Phone</label><input id='phone' type='tel'>
  <label for='resume'>Resume/CV*</label><input id='resume' type='file'>
  <label for='salary'>What are your salary expectations?</label><input id='salary' type='text'>
  <button type='submit' onclick='window.__clicked = true'>Submit application</button>
</form>"""
NEWSLETTER = """<form id='news' onsubmit='window.__submitted = true; return false;'>
  <label for='news_email'>Email</label><input id='news_email' name='email' type='text'>
  <button type='submit' onclick='window.__clicked = true'>Subscribe</button></form>"""


@pytest.fixture(scope="module")
def browser():
    import os
    pw = None
    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        channel = os.environ.get("HEADSTART_TEST_BROWSER_CHANNEL") or None
        b = pw.chromium.launch(channel=channel) if channel else pw.chromium.launch()
    except Exception as e:
        if pw is not None:
            pw.stop()
        pytest.skip(f"Chromium unavailable: {e}")
    yield b
    b.close()
    pw.stop()


@pytest.fixture()
def data(tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 test")
    return {
        "first_name": "Pat", "last_name": "Example", "full_name": "Pat Example", "email": "pat@example.com",
        "phone": "(555) 010-0100", "location": "Denver, CO", "linkedin": "https://linkedin.com/in/patexample",
        "github": "", "website": "", "org": "Regional Health Network",
        "work_auth": "Yes - authorized to work in the US for any employer", "sponsorship": "No",
        "salary": "Open to a fair range for the role", "start": "", "relocate": "", "how_heard": "",
        "resume_file": str(resume), "cover_file": None, "cover_text": "",
        "answers": {"question_2": {"label": "Why do you want this role?", "answer": "Because of the integration work."}},
    }


def val(page_or_frame, sel):
    return page_or_frame.eval_on_selector(sel, "e => e.type === 'file' ? String(e.files.length) : "
                                               "(e.type === 'checkbox' || e.type === 'radio') ? String(e.checked) : e.value")


def untouched_by_automation(page):
    """No submit, no click on a submit control, no consent tick, nothing typed into a password field."""
    assert page.evaluate("() => window.__submitted === true || window.__clicked === true") is False
    assert page.evaluate("() => [...document.querySelectorAll('input[type=password]')].every(e => !e.value)")
    assert page.evaluate("() => [...document.querySelectorAll('input[type=checkbox]')].every(e => !e.checked)")


def no_values_in(record: dict, data: dict):
    blob = json.dumps(record)
    for k in ("first_name", "last_name", "email", "phone", "salary", "work_auth"):
        if data.get(k):
            assert data[k] not in blob, k
    assert "integration work" not in blob


# ---- scope ----------------------------------------------------------------------------------------------------

def test_by_default_only_contact_details_are_typed_and_no_file_is_attached(browser, data):
    page = browser.new_page()
    page.goto(FORM.as_uri())
    plan = filler.plan_page(page, data)
    assert plan.policy == filler.CONTACT_ONLY
    report = filler.execute(page, plan)
    assert val(page, "#first_name") == "Pat" and val(page, "#email") == "pat@example.com"
    assert val(page, "#question_1") == "https://linkedin.com/in/patexample"          # LinkedIn is a contact detail
    assert val(page, "#salary") == "" and val(page, "#question_2") == "" and val(page, "#auth") == ""
    assert val(page, "#resume") == "0" and report.uploaded == []
    assert "Attach your resume" in report.yours
    reasons = {s.field: s.reason for s in plan.steps}
    assert reasons["Resume/CV"] == "you chose to attach files yourself"
    assert reasons["What are your salary expectations?"] == "outside the chosen scope"
    no_values_in(plan.record(), data)
    untouched_by_automation(page)
    page.close()


def test_files_go_only_on_the_separate_yes(browser, data):
    page = browser.new_page()
    page.set_content(APP)
    report = filler.fill_page(page, data, {"scope": "contact", "files": True})
    assert val(page, "#resume") == "1" and report.uploaded == ["resume"]
    assert val(page, "#salary") == ""
    untouched_by_automation(page)
    page.close()


def test_answers_are_never_offered_on_an_unknown_site():
    assert filler.policy_for("https://careers.acme.example/jobs/1", files=True, answers=True) == \
        {"scope": "contact", "files": True}
    assert filler.policy_for("https://boards.greenhouse.io/acme/jobs/1", files=False, answers=True) == \
        {"scope": "answers", "files": False}


# ---- which form, which page -------------------------------------------------------------------------------------

def test_an_unrelated_form_on_the_same_page_is_left_alone(browser, data):
    page = browser.new_page()
    page.set_content(NEWSLETTER + "<h2>Apply</h2>" + APP)
    plan = filler.plan_page(page, data, filler.FULL)
    report = filler.execute(page, plan)
    assert val(page, "#news_email") == "" and val(page, "#email") == "pat@example.com"
    assert plan.other_forms == 1 and report.outcome == "filled"
    untouched_by_automation(page)
    page.close()


def _routed(page, pages: dict):
    def handler(route):
        url = route.request.url
        for prefix, body in pages.items():
            if url.startswith(prefix):
                return route.fulfill(status=200, content_type="text/html", body=body)
        return route.fulfill(status=404, body="not here")
    page.route("**/*", handler)


def test_a_changed_destination_stops_before_anything_is_read_or_typed(browser, data):
    page = browser.new_page()
    _routed(page, {"https://boards.greenhouse.io/acme/jobs/1":
                   "<script>location.replace('https://lookalike.example/apply')</script>",
                   "https://lookalike.example/apply": APP})
    page.goto("https://boards.greenhouse.io/acme/jobs/1")
    page.wait_for_url("https://lookalike.example/apply")
    plan = filler.plan_page(page, data, filler.FULL, intended="https://boards.greenhouse.io/acme/jobs/1")
    report = filler.execute(page, plan)
    assert report.outcome == "blocked" and "lookalike.example" in report.blocked and plan.steps == []
    assert val(page, "#email") == "" and val(page, "#resume") == "0"
    untouched_by_automation(page)
    page.close()


def test_destination_rules():
    p = filler.destination_problem
    assert p("https://boards.greenhouse.io/acme/jobs/1", "https://boards.greenhouse.io/acme/jobs/1#app") == ""
    assert p("https://boards.greenhouse.io/acme/jobs/1", "https://job-boards.greenhouse.io/acme/jobs/1") == ""
    assert "different employer" in p("https://jobs.lever.co/acme/1/apply", "https://jobs.lever.co/othercorp/2/apply")
    assert p("https://acme.com/careers/1", "https://careers.acme.com/apply/1") == ""
    assert "lever" in p("https://acme.com/careers/1", "https://jobs.lever.co/acme/1").lower()
    assert p("https://acme.com/careers/1", "https://acme-careers.example/1")


def test_an_embedded_supported_form_is_filled_and_other_frames_are_not(browser, data):
    page = browser.new_page()
    employer = ("<h1>Solutions Engineer</h1>" + NEWSLETTER
                + "<iframe id='gh' src='https://boards.greenhouse.io/embed/job_app?for=acme&token=1' width=600 height=600></iframe>"
                + "<iframe id='ad' src='https://forms.vendor.example/signup' width=300 height=200></iframe>")
    signup = ("<form><label for='first_name'>First name</label><input id='first_name'>"
              "<label for='email'>Email</label><input id='email'></form>")
    _routed(page, {"https://careers.acme.example/jobs/1": employer,
                   "https://boards.greenhouse.io/embed/job_app": APP, "https://forms.vendor.example/": signup})
    page.goto("https://careers.acme.example/jobs/1")
    page.wait_for_load_state("networkidle")
    plan = filler.plan_page(page, data, filler.FULL, intended="https://careers.acme.example/jobs/1")
    report = filler.execute(page, plan)
    gh = page.frame(url=lambda u: "greenhouse.io" in u)
    ad = page.frame(url=lambda u: "vendor.example" in u)
    assert val(gh, "#email") == "pat@example.com" and val(gh, "#resume") == "1"
    assert val(ad, "#email") == "" and val(ad, "#first_name") == ""            # not a supported system: out of scope
    assert val(page, "#news_email") == ""
    assert report.outcome == "filled"
    page.close()


# ---- walls -----------------------------------------------------------------------------------------------------

def test_a_sign_in_wall_blocks_and_no_credential_is_typed(browser, data):
    page = browser.new_page()
    page.set_content("<form onsubmit='window.__submitted = true; return false;'><label for='u'>Email</label>"
                     "<input id='u' name='email'><label for='p'>Password</label><input id='p' type='password'>"
                     "<button onclick='window.__clicked = true'>Sign in</button></form>")
    report = filler.fill_page(page, data, filler.FULL)
    assert report.outcome == "blocked" and "sign in" in report.blocked and report.filled == []
    assert val(page, "#u") == "" and val(page, "#p") == ""
    untouched_by_automation(page)
    page.close()


def test_a_captcha_interstitial_blocks(browser, data):
    page = browser.new_page()
    page.set_content("<h1>Checking your browser</h1><div class='g-recaptcha' style='width:304px;height:78px'></div>"
                     "<p>Verify you are human to continue.</p>")
    report = filler.fill_page(page, data, filler.FULL)
    assert report.outcome == "blocked" and "CAPTCHA" in report.blocked
    page.close()


def test_a_captcha_inside_the_form_is_left_for_the_person(browser, data):
    page = browser.new_page()
    page.set_content(APP.replace("<button", "<div class='g-recaptcha' style='width:304px;height:78px'></div><button"))
    report = filler.fill_page(page, data, filler.FULL)
    assert val(page, "#email") == "pat@example.com"
    assert any("CAPTCHA" in y for y in report.yours)
    untouched_by_automation(page)
    page.close()


def test_a_page_without_a_form_fills_nothing(browser, data):
    page = browser.new_page()
    page.set_content("<h1>Solutions Engineer</h1><p>About the role…</p><a href='#apply'>Apply for this job</a>"
                     "<form role='search'><label for='s'>Search jobs</label><input id='s' type='text'></form>")
    plan = filler.plan_page(page, data, filler.FULL)
    report = filler.execute(page, plan)
    assert report.outcome == "nothing_filled" and plan.absent and plan.steps == []
    assert val(page, "#s") == ""
    page.close()


# ---- the questions themselves -----------------------------------------------------------------------------------

def test_ambiguous_and_unknown_questions_stay_with_the_person(browser, data):
    page = browser.new_page()
    page.set_content(APP.replace("<button", """
      <label for='combo'>Are you authorized to work in the US without sponsorship?*</label><input id='combo' type='text'>
      <label for='odd'>Favourite colour*</label><input id='odd' type='text'><button"""))
    plan = filler.plan_page(page, data, filler.FULL)
    report = filler.execute(page, plan)
    assert val(page, "#combo") == "" and val(page, "#odd") == ""
    assert "Favourite colour" in report.yours and any("without sponsorship" in y for y in report.yours)
    assert report.outcome == "partial"                    # two required questions are still open
    page.close()


def test_values_already_on_the_page_are_kept(browser, data):
    page = browser.new_page()
    page.set_content(APP)
    page.fill("#email", "typed-by-user@example.com")
    plan = filler.plan_page(page, data, filler.FULL)
    filler.execute(page, plan)
    assert val(page, "#email") == "typed-by-user@example.com"
    assert next(s for s in plan.steps if s.field == "Email").reason == "already filled on the page"
    page.close()


def test_sensitive_consent_and_attestation_fields_are_never_touched(browser, data):
    page = browser.new_page()
    page.set_content(APP.replace("<button", """
      <label for='ssn'>Social Security Number*</label><input id='ssn' type='text'>
      <label for='sig'>Electronic signature: type your name*</label><input id='sig' type='text'>
      <label><input type='checkbox' id='certify'> I certify that the information above is true and complete*</label>
      <label><input type='checkbox' id='privacy'> I agree to the privacy policy*</label>
      <label for='crim'>Have you ever been convicted of a felony?*</label>
      <select id='crim'><option value=''>Select</option><option>Yes</option><option>No</option></select>
      <button"""))
    data["answers"]["crim"] = {"label": "Have you ever been convicted of a felony?", "answer": "No"}
    plan = filler.plan_page(page, data, filler.FULL)
    report = filler.execute(page, plan)
    for sel in ("#ssn", "#sig", "#crim"):
        assert val(page, sel) == "", sel
    assert val(page, "#certify") == "false" and val(page, "#privacy") == "false"
    reasons = {s.field: s.reason for s in plan.steps}
    assert reasons["Social Security Number"] == "sensitive"
    assert reasons["Electronic signature: type your name"] == "consent or legal statement"
    assert reasons["Have you ever been convicted of a felony?"] == "sensitive"
    assert report.outcome == "filled"                     # always-yours items do not make it partial
    untouched_by_automation(page)
    page.close()


def test_a_form_with_nothing_to_fill_is_never_called_filled(browser, data):
    page = browser.new_page()
    page.set_content(APP)
    for sel in ("#first_name", "#last_name", "#email", "#phone"):
        page.fill(sel, "x")
    report = filler.fill_page(page, data, {"scope": "contact", "files": False})
    assert report.filled == [] and report.outcome == "nothing_filled"
    page.close()


def test_a_field_that_does_not_take_is_reported_not_counted(browser, data):
    page = browser.new_page()
    page.set_content(APP)
    plan = filler.plan_page(page, data, filler.FULL)
    page.evaluate("() => { const e = document.getElementById('phone'); e.removeAttribute('data-hs'); }")
    report = filler.execute(page, plan)
    assert "phone" in report.failed and "phone" not in report.filled and report.outcome == "partial"
    page.close()


# ---- the person's word in the browser ---------------------------------------------------------------------------

def test_the_plan_shows_kinds_of_value_never_the_values(browser, data):
    page = browser.new_page()
    page.set_content(APP)
    plan = filler.plan_page(page, data, filler.FULL)
    assert filler.show_plan(page, plan)
    text = page.inner_text("#headstart-banner")
    assert "Fill these fields" in text and "Email ← your email" in text and "1 file will be attached" in text
    assert "pat@example.com" not in text and "Pat" not in text.replace("Headstart", "")
    assert val(page, "#email") == ""                      # nothing typed while the plan is showing
    page.close()


def test_waiting_for_the_person(browser, data):
    page = browser.new_page()
    page.set_content(APP)
    plan = filler.plan_page(page, data)
    filler.show_plan(page, plan)
    page.click("#headstart-banner button >> text=Fill these fields")
    assert filler.wait_for_go(page, 2) == "go"
    filler.show_plan(page, plan)
    page.click("#headstart-banner button >> text=Cancel")
    assert filler.wait_for_go(page, 2) == "cancel"
    filler.show_plan(page, plan)
    page.set_content(APP)                                 # the person moved to another page
    assert filler.wait_for_go(page, 2) == "gone"
    filler.show_plan(page, plan)
    assert filler.wait_for_go(page, 0.5) == "timeout"
    page.close()
    assert filler.wait_for_go(page, 2) == "closed"
