"""The form filler against a local page: fills what it may, never submits."""
from pathlib import Path

import pytest

from headstart.apply import filler

FORM = Path(__file__).parent / "fixtures" / "form.html"


@pytest.fixture(scope="module")
def browser():
    import os
    pw = None
    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        channel = os.environ.get("HEADSTART_TEST_BROWSER_CHANNEL") or None     # "msedge" on Windows
        b = pw.chromium.launch(channel=channel) if channel else pw.chromium.launch()
    except Exception as e:      # Chromium not installed on this machine
        # Stop Playwright before skipping: a started-but-never-stopped sync_playwright leaves its event
        # loop marked as running on this thread, and every later asyncio.run() in the session fails.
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
    letter = tmp_path / "letter.pdf"
    letter.write_bytes(b"%PDF-1.4 test")
    return {
        "first_name": "Pat", "last_name": "Example", "full_name": "Pat Example", "email": "pat@example.com",
        "phone": "(555) 010-0100", "location": "Denver, CO", "linkedin": "https://linkedin.com/in/patexample",
        "github": "", "website": "", "org": "Regional Health Network",
        "work_auth": "Yes - authorized to work in the US for any employer", "sponsorship": "No",
        "salary": "Open to a fair range for the role", "start": "", "relocate": "", "how_heard": "A friend at the company",
        "resume_file": str(resume), "cover_file": str(letter), "cover_text": "Letter body.",
        "answers": {"question_2": {"label": "Why do you want this role?", "answer": "Because of the integration work."}},
    }


def test_fills_allowed_fields_and_never_submits(browser, data):
    page = browser.new_page()
    page.goto(FORM.as_uri())
    report = filler.fill_page(page, data, filler.FULL)
    filler.show_banner(page, report)
    val = lambda sel: page.eval_on_selector(sel, "e => e.value")

    assert val("#first_name") == "Pat" and val("#last_name") == "Example"
    assert val("#email") == "pat@example.com" and val("#phone") == "(555) 010-0100"
    assert val("#question_1") == "https://linkedin.com/in/patexample"
    assert val("#question_2") == "Because of the integration work."
    assert val("#salary") == "Open to a fair range for the role"
    assert page.eval_on_selector("#resume", "e => e.files.length") == 1
    assert page.eval_on_selector("#cover_letter", "e => e.files.length") == 1
    assert val("#auth") == "Yes"
    assert page.eval_on_selector("input[name=sponsor][value=n]", "e => e.checked") is True

    # left alone: no value for it, another country's question, demographics, passwords
    assert val("#question_3") == "" and val("#start") == "" and val("#preferred_name") == ""
    assert val("#ireland") == ""
    assert val("#gender") == ""
    assert page.eval_on_selector_all("input[name='eeo[veteran]']", "els => els.some(e => e.checked)") is False
    assert val("#pw") == ""

    # the one thing that must never happen
    assert page.evaluate("() => window.__submitted === true || window.__clicked === true") is False

    yours = " | ".join(report.yours)
    assert "Describe your favourite integration" in yours and "When could you start" in yours
    assert "Ireland" in yours and "Demographic" in yours and "press Submit" in yours
    assert page.locator("#headstart-banner").count() == 1
    # the form still has a required question nobody had an answer for, so the session is partial, not filled
    assert report.outcome == "partial" and report.uploaded == ["resume", "cover letter"]
    page.close()


def test_existing_values_are_not_overwritten(browser, data):
    page = browser.new_page()
    page.goto(FORM.as_uri())
    page.fill("#email", "typed-by-user@example.com")
    filler.fill_page(page, data)
    assert page.eval_on_selector("#email", "e => e.value") == "typed-by-user@example.com"
    page.close()


def test_sign_in_wall_stops_everything(browser, data):
    page = browser.new_page()
    page.set_content("<form><label>Email<input type='text' id='email'></label>"
                     "<label>Password<input type='password'></label><button>Sign in</button></form>")
    report = filler.fill_page(page, data, filler.FULL)
    assert report.blocked and report.filled == [] and report.outcome == "blocked"
    assert page.eval_on_selector("#email", "e => e.value") == ""
    page.close()


def test_submit_like_controls_are_never_clickable(browser):
    page = browser.new_page()
    page.set_content("<button id='b'>Next</button><input id='s' type='submit' value='Go'><a id='a' href='#'>x</a>"
                     "<input id='t' type='text' role='combobox'>")
    f = page.main_frame
    assert not filler._safe_to_click(f, "#b") and not filler._safe_to_click(f, "#s") and not filler._safe_to_click(f, "#a")
    assert filler._safe_to_click(f, "#t")
    page.close()


def test_classification():
    f = lambda **k: {"id": "", "name": "", "type": "text", "tag": "input", "role": "", "label": "", "group": "", **k}
    assert filler.classify(f(id="first_name")) == "first_name"
    assert filler.classify(f(name="urls[LinkedIn]")) == "linkedin"
    assert filler.classify(f(id="_systemfield_email")) == "email"
    assert filler.classify(f(id="gender", label="Gender")) == "eeo"
    assert filler.classify(f(name="eeo[race]", tag="select")) == "eeo"
    assert filler.classify(f(type="password", label="Password")) == "skip"
    assert filler.classify(f(label="Are you authorized to work in the US without sponsorship?")) is None
    assert filler.classify(f(label="Will you require visa sponsorship?")) == "sponsorship"
    assert filler.classify(f(label="Company name")) is None


def test_model_suggested_choices_are_shown_not_selected(browser, data):
    data["answers"] = {"question_9": {"label": "Have you worked here before?", "answer": "No"},
                       "question_8": {"label": "Tell us about a project", "answer": "An audit of SSO integrations."}}
    page = browser.new_page()
    page.set_content("<form><label for='question_9'>Have you worked here before?*</label>"
                     "<select id='question_9'><option value=''>Select…</option><option>Yes</option><option>No</option></select>"
                     "<label for='question_8'>Tell us about a project*</label><textarea id='question_8'></textarea></form>")
    report = filler.fill_page(page, data, filler.FULL)
    assert page.eval_on_selector("#question_9", "e => e.value") == ""
    assert page.eval_on_selector("#question_8", "e => e.value") == "An audit of SSO integrations."
    assert any("suggested: No" in y for y in report.yours)
    page.close()
