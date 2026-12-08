"""F: a packet built without a browser (DOCX only) gets its PDFs once a browser is available again; files are
staged and moved into place together; a missing file is rebuilt; one browser serves every layout pass."""
from pathlib import Path

import pytest

from headstart import db, pipeline, render
from headstart.llm import MockEngine
from headstart.worker import Worker


@pytest.fixture()
def packet(cfg):
    jid = pipeline.add_manual(cfg, "https://example.com/1", "Acme", "Solutions Engineer", "Remote - US",
                              "Run technical discovery and demos. Okta experience required.")
    Worker(cfg, engine=MockEngine(cfg)).drain()
    return db.latest_packet(jid)["id"]


@pytest.fixture()
def real_browser():
    """Skip where no browser can print PDFs (CI runners, a fresh checkout without `playwright install`)."""
    render._probe.update(at=-1e9, ok=None)
    if not render.pdf_ready():
        render._probe.update(at=-1e9, ok=None)
        pytest.skip("no browser to print PDFs on this machine")
    yield


def no_browser(v, channel=""):
    render._probe.update(at=render.time.monotonic(), ok=False)
    return render.SIZES[0], None, None, None


def test_a_docx_only_packet_gets_pdfs_when_a_browser_is_back(cfg, real_browser, packet, monkeypatch):
    real = render._layout
    monkeypatch.setattr(render, "_layout", no_browser)
    files = render.render_packet(packet, cfg)
    assert files.get("resume_docx") and not files.get("resume_pdf")
    assert render.ensure_rendered(packet, cfg) == files                     # no browser: nothing is retried
    monkeypatch.setattr(render, "_layout", real)
    render._probe.update(at=-1e9, ok=None)                                  # the browser came back
    files = render.ensure_rendered(packet, cfg)
    assert Path(files["resume_pdf"]).read_bytes().startswith(b"%PDF") and Path(files["letter_pdf"]).exists()
    assert db.packet(packet)["files"]["resume_pdf"] == files["resume_pdf"]


def test_a_missing_file_is_rebuilt_and_no_partial_file_is_left(cfg, packet):
    files = render.ensure_rendered(packet, cfg)
    Path(files["letter_docx"]).unlink()
    again = render.ensure_rendered(packet, cfg)
    assert Path(again["letter_docx"]).exists()
    assert not list(Path(again["resume_docx"]).parent.glob("*.partial"))


def test_an_interrupted_render_leaves_the_old_files_whole(cfg, packet, monkeypatch):
    files = render.ensure_rendered(packet, cfg)
    before = Path(files["resume_docx"]).read_bytes()
    monkeypatch.setattr(render, "letter_docx", lambda v: (_ for _ in ()).throw(RuntimeError("disk full")))
    with pytest.raises(RuntimeError):
        render.render_packet(packet, cfg)
    assert Path(files["resume_docx"]).read_bytes() == before                # nothing was swapped in
    assert not list(Path(files["resume_docx"]).parent.glob("*.partial"))


def test_every_layout_pass_and_the_letter_share_one_browser(cfg, real_browser, packet, monkeypatch):
    from playwright.sync_api._generated import BrowserType
    launches, real = [], BrowserType.launch
    monkeypatch.setattr(BrowserType, "launch", lambda self, *a, **k: launches.append(1) or real(self, *a, **k))
    monkeypatch.setattr(render, "page_count", lambda pdf: 2)               # never fits: every size is tried
    files = render.render_packet(packet, cfg)
    assert len(launches) == 1 and files["font_size"] == render.SIZES[-1] and files["letter_pdf"]


def test_insights_report_calls_requests_and_limits(cfg):
    from fastapi.testclient import TestClient
    from headstart.web.app import make_app
    db.insert("llm_calls", {"ts": render.now_iso(), "purpose": "draft", "model": "m", "ok": 1, "duration_ms": 4000,
                            "cost_usd": 0.02, "provider": "anthropic", "attempts": 2, "repairs": 1, "priced": 1})
    db.insert("llm_calls", {"ts": render.now_iso(), "purpose": "draft", "model": "m", "ok": 0, "duration_ms": 9000,
                            "provider": "anthropic", "attempts": 1, "failure": "timeout", "priced": 1})
    cfg["ai"]["daily_spend_limit_usd"] = 5
    html = TestClient(make_app(cfg)).get("/insights").text
    assert "(1 repair)" in html and "timeout 1" in html and "4.0 / 9.0" in html
    assert "Today's AI limits" in html and "Limits reset at" in html and "starts again on its own" in html


def test_the_apply_kit_says_to_use_the_manual_kit_when_no_browser_is_available(cfg, packet, monkeypatch):
    from fastapi.testclient import TestClient
    from headstart.web.app import make_app
    jid = db.packet(packet)["job_id"]
    c = TestClient(make_app(cfg))
    monkeypatch.setattr(render, "browser_known_missing", lambda: True)
    html = c.get(f"/job/{jid}/apply").text
    assert "Use the manual kit for this form." in html and "Open the employer's application" in html
    assert 'id="prefill"' not in html
    monkeypatch.setattr(render, "browser_known_missing", lambda: False)
    assert "Use the manual kit for this form." not in c.get(f"/job/{jid}/apply").text


def test_a_missing_browser_is_known_only_from_a_recent_failed_probe(monkeypatch):
    import importlib.util
    monkeypatch.setattr(render, "_probe", {"at": render.time.monotonic(), "ok": False})
    assert render.browser_known_missing()                                  # just failed
    monkeypatch.setattr(render, "_probe", {"at": render.time.monotonic() - 3600, "ok": False})
    assert not render.browser_known_missing()                              # an old failure is not trusted
    monkeypatch.setattr(render, "_probe", {"at": -1e9, "ok": None})
    assert not render.browser_known_missing()                              # never probed: page views launch nothing
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert render.browser_known_missing()                                  # the browser library is not installed
