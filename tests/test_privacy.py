"""C2: local-only by default, remote access only on purpose (and read-and-triage), device sign-outs, size limits,
removable imported text, and diagnostics that leave secrets and personal details out."""
import io
import json
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from headstart import access, db, diagnostics, onboarding as ob, pipeline, secretbox, security
from headstart.config import DEFAULTS
from headstart.web.app import make_app

DESC = "Run technical discovery and demos. Remote anywhere in the United States."
PHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile Safari/604.1"
TAILNET = ("100.101.102.103", 50000)


def remote_on(cfg, mode="tailscale"):
    cfg["dashboard"].update(host="0.0.0.0", remote=mode, password="correct horse")


def test_a_default_install_listens_on_this_computer_only(cfg):
    assert DEFAULTS["dashboard"]["host"] == "127.0.0.1"
    assert security.bind_plan(cfg["dashboard"]) == {"host": "127.0.0.1", "mode": "", "refused": None}
    cfg["dashboard"]["password"] = "pw"
    lan = TestClient(make_app(cfg), follow_redirects=False, client=("192.168.1.50", 50000))
    r = lan.get("/login")
    assert r.status_code == 403 and "only available on the computer" in r.text


def test_remote_access_without_a_password_stays_local_and_says_why(cfg):
    cfg["dashboard"].update(host="0.0.0.0", remote="tailscale", password="")
    plan = security.bind_plan(cfg["dashboard"])
    assert plan["host"] == "127.0.0.1" and plan["mode"] == "" and "password" in plan["refused"]
    assert TestClient(make_app(cfg), client=TAILNET).get("/login").status_code == 403


def test_a_pre_05_network_bind_with_a_password_is_read_as_home_network(cfg):
    cfg["dashboard"].update(host="0.0.0.0", remote="", password="pw")
    assert security.bind_plan(cfg["dashboard"])["mode"] == "lan"


def test_turning_pushes_on_leaves_the_dashboard_local(cfg, monkeypatch):
    import headstart.cli
    monkeypatch.setattr(headstart.cli, "_lan_ip", lambda: "192.168.1.20")
    c = TestClient(make_app(cfg), follow_redirects=False)
    page = c.get("/setup/phone").text                              # makes a topic and password if missing
    assert "Pushes do not open the dashboard to your phone" in page and "never your resume" in page.lower()
    r = c.post("/setup/phone", data={"server": "https://ntfy.sh", "topic": "my-private-topic-123"})
    assert r.status_code == 303
    d = cfg["dashboard"]
    assert cfg["notify"]["ntfy"]["topic"] == "my-private-topic-123"
    assert d["host"] == "127.0.0.1" and security.remote_mode(d) == "" and "192.168" not in d["public_url"]


def test_over_tailscale_a_phone_signs_in_reads_and_triages_but_cannot_approve_or_change_settings(cfg):
    remote_on(cfg)
    job_id = pipeline.add_manual(cfg, "https://example.com/1", "Acme", "Solutions Engineer", "Remote - US", DESC)
    phone = TestClient(make_app(cfg), follow_redirects=False, client=TAILNET, headers={"user-agent": PHONE_UA})
    assert phone.get("/today").status_code == 303                                 # must sign in
    assert phone.post("/login", data={"password": "correct horse"}).status_code == 303
    assert phone.get("/today").status_code == 200 and phone.get(f"/job/{job_id}").status_code == 200
    for path in ("/setup/ai", "/setup/phone", "/system/diagnostics"):
        assert phone.get(path).status_code == 403, path                         # sensitive settings stay home
    r = phone.post(f"/job/{job_id}/approve", data={})
    assert r.status_code == 403 and "on the computer running Headstart" in r.text
    assert phone.post("/setup/phone", data={"topic": "stolen-topic-99"}).status_code == 403
    assert cfg["notify"]["ntfy"]["topic"] != "stolen-topic-99"
    assert phone.post(f"/job/{job_id}/skip", data={"reason": "not for me"}).status_code == 303   # triage is fine
    assert db.job(job_id)["status"] == "skipped"
    other = TestClient(make_app(cfg), client=("192.168.1.50", 50000))
    assert other.get("/login").status_code == 403                                 # Tailscale only, not the LAN


def test_sessions_are_listed_and_a_lost_phone_can_be_signed_out(cfg):
    remote_on(cfg)
    phone = TestClient(make_app(cfg), follow_redirects=False, client=TAILNET, headers={"user-agent": PHONE_UA})
    phone.post("/login", data={"password": "correct horse"})
    here = TestClient(make_app(cfg), follow_redirects=False)
    here.post("/login", data={"password": "correct horse"})
    rows = access.sessions()
    assert {(r["device"], r["local"]) for r in rows} >= {("iPhone, Safari", False)}
    page = here.get("/system").text
    assert "Signed-in browsers" in page and "iPhone, Safari" in page and "another device" in page
    assert "this browser" in page and "On, over Tailscale" in page
    sid = next(r["id"] for r in rows if not r["local"])
    r = here.post(f"/devices/{sid}/signout")
    assert r.status_code == 303 and r.headers["location"].endswith("#access")
    assert phone.get("/today").status_code == 303                                 # signed out
    assert here.get("/today").status_code == 200                                  # this computer still in
    assert not access.revoke("not-a-hash")


def test_a_phone_can_return_the_dashboard_to_this_computer_only(cfg):
    remote_on(cfg)
    phone = TestClient(make_app(cfg), follow_redirects=False, client=TAILNET, headers={"user-agent": PHONE_UA})
    phone.post("/login", data={"password": "correct horse"})
    r = phone.post("/devices/remote/off")
    assert r.status_code == 200 and "Remote access is off" in r.text and "Pushes still reach" in r.text
    assert cfg["dashboard"]["host"] == "127.0.0.1" and security.bind_plan(cfg["dashboard"])["mode"] == ""
    saved = yaml.safe_load(cfg.config_file.read_text())
    assert saved["dashboard"]["host"] == "127.0.0.1"
    assert phone.get("/today").status_code == 403                                 # at once, before a restart
    assert all(s["local"] for s in access.sessions())


def test_oversized_bodies_are_refused_before_they_are_read(cfg):
    c = TestClient(make_app(cfg), follow_redirects=False)
    big = b"x" * (3 * 1024 * 1024)
    r = c.post("/job/1/edit", content=big, headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413 and "Nothing was read" in r.text

    def stream():                                                   # no Content-Length: stopped while reading
        for _ in range(40):
            yield b"y" * (128 * 1024)
    r = c.post("/job/1/edit", content=stream(), headers={"content-type": "application/x-www-form-urlencoded",
                                                         "accept": "application/json"})
    assert r.status_code == 413 and "larger than 2 MB" in r.text


def _upload(c, name, data, kind="resume"):
    r = c.post("/setup/history/upload", data={"kind": kind}, files=[("files", (name, data))])
    assert r.status_code == 303
    from urllib.parse import unquote_plus
    return unquote_plus(r.headers["location"])


def test_large_or_malformed_imports_fail_with_a_message_and_change_nothing(cfg):
    c = TestClient(make_app(cfg), follow_redirects=False)
    assert "larger than 15 MB" in _upload(c, "huge.pdf", b"%PDF-" + b"0" * (16 * 1024 * 1024))
    assert "could not be read" in _upload(c, "broken.pdf", b"%PDF-1.7 this is not really a pdf")
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"\0" * (110 * 1024 * 1024))
    assert "expands to far more" in _upload(c, "resume.docx", bomb.getvalue())
    assert "damaged" in _upload(c, "resume.docx", b"PK\x03\x04 truncated")
    many = io.BytesIO()
    with zipfile.ZipFile(many, "w") as z:
        z.writestr("Profile.csv", "First Name,Last Name\nPat,Example\n")
        for i in range(ob.MAX_ENTRIES + 1):
            z.writestr(f"junk/{i}.txt", "")
    assert "far more files" in _upload(c, "export.zip", many.getvalue(), kind="linkedin")
    assert ob.sources() == [] and not ob.linkedin_export()


def test_imported_text_can_be_removed_without_touching_the_career_bank(cfg):
    ob.add_source("resume", "resume.pdf", "Pat Example. Clinical Systems Analyst. " * 20)
    ob.set_linkedin_export({"positions": [], "skills": []})
    bank_before = (cfg.root / "config" / "profile.yaml").read_text() if (cfg.root / "config" / "profile.yaml").exists() \
        else None
    profile = cfg.path("profile").read_text()
    c = TestClient(make_app(cfg), follow_redirects=False)
    page = c.get("/system").text
    assert "Remove imported text" in page and "resume.pdf" in page
    r = c.post("/system/imports/clear")
    assert r.status_code == 303 and "career bank and answers are unchanged" in r.headers["location"].replace("%20", " ")
    assert ob.sources() == [] and ob.linkedin_export() is None
    assert cfg.path("profile").read_text() == profile
    assert bank_before is None or (cfg.root / "config" / "profile.yaml").read_text() == bank_before
    assert "None kept" in c.get("/system").text


def test_diagnostics_leave_out_secrets_and_personal_details(cfg):
    ob.save_settings(cfg, {"ai": {"api_key": "sk-ant-api03-SUPERSECRETVALUE123456"},
                           "notify": {"ntfy": {"topic": "headstart-privatetopic77", "token": "tk_abcdefghijklmnopqrstu"}},
                           "radar": {"imap": {"password": "mail-pass-9911"}},
                           "dashboard": {"password": "dash-pass-4242"}})
    (cfg.data_dir / "headstart.log").write_text("\n".join([
        "INFO prefill for Pat Example <pat@example.com> phone (555) 010-0100 at linkedin.com/in/patexample",
        "WARNING push to https://ntfy.sh/headstart-privatetopic77 failed: 401",
        "ERROR AI call: Authorization: Bearer sk-ant-api03-SUPERSECRETVALUE123456 rejected",
        "INFO fetched https://example.com/jobs?token=abc123xyz&page=2",
        "INFO someone else wrote from jane.doe@other.example, call 303-555-0199",
        "INFO mailbox login with mail-pass-9911 ok; dashboard dash-pass-4242",
        "INFO board Greenhouse acme returned 12 roles"]) + "\n")
    data = diagnostics.bundle(cfg)
    z = zipfile.ZipFile(io.BytesIO(data))
    assert set(z.namelist()) == {"about.json", "settings.yaml", "log.txt", "README.txt"}
    text = "\n".join(z.read(n).decode() for n in z.namelist())
    for leaked in ("SUPERSECRETVALUE", "privatetopic77", "tk_abcdefghij", "mail-pass-9911", "dash-pass-4242",
                   "Pat Example", "pat@example.com", "555) 010-0100", "patexample", "abc123xyz", "jane.doe",
                   "303-555-0199"):
        assert leaked not in text, leaked
    log = z.read("log.txt").decode()
    assert "[name]" in log and "[email]" in log and "[secret]" in log and "[phone]" in log
    assert "board Greenhouse acme returned 12 roles" in log                      # what helps diagnose remains
    about = json.loads(z.read("about.json"))
    assert about["remote_access"] == "off" and "queue" in about and about["counts"]["jobs"] == 0
    c = TestClient(make_app(cfg), follow_redirects=False)
    c.post("/login", data={"password": "dash-pass-4242"})
    r = c.get("/system/diagnostics")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"


def test_the_cli_writes_diagnostics_without_the_dashboard(cfg, tmp_path, monkeypatch):
    from click.testing import CliRunner
    from headstart import cli
    monkeypatch.setattr(cli, "load_config", lambda *args, **kw: cfg)
    out = tmp_path / "d.zip"
    r = CliRunner().invoke(cli.main, ["diagnostics", "-o", str(out)])
    assert r.exit_code == 0, r.output
    assert zipfile.ZipFile(out).namelist()


def test_a_secret_from_another_computer_says_where_to_enter_it_again(cfg):
    try:
        secretbox.unseal({"ai": {"api_key": "kc:v1:c2VhbGVkLWVsc2V3aGVyZQ=="}})
        assert "ai.api_key" in secretbox.UNREADABLE
        page = TestClient(make_app(cfg)).get("/today").text
        assert "Your AI key was saved on another computer" in page and "/setup/ai" in page
        secretbox.unseal({"ai": {"api_key": "sk-plain"}})                         # entered again
        assert "ai.api_key" not in secretbox.UNREADABLE
    finally:
        secretbox.UNREADABLE.clear()


def test_setup_pages_say_what_each_flow_sends(cfg):
    c = TestClient(make_app(cfg))
    assert "What the AI sees" in c.get("/setup/ai").text
    assert "stays on this computer" in c.get("/setup/history").text
    extras = c.get("/setup/extras").text
    assert "Only messages that match an application are kept" in extras
