"""C1: verified backups and a staged, recoverable restore."""
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest
import yaml

from headstart import backup as bk
from headstart import db, pipeline, render
from headstart.config import make_config
from headstart.llm import MockEngine
from headstart.worker import Worker

from conftest import PROFILE, private_file

DESC = "Run technical discovery and demos. Remote anywhere in the United States."


def home(tmp_path, name):
    """A whole Headstart home (config + data) at tmp_path/name."""
    root = tmp_path / name
    (root / "config").mkdir(parents=True)
    (root / "config" / "profile.yaml").write_text(yaml.safe_dump(PROFILE, sort_keys=False))
    (root / "config" / "answers.yaml").write_text("how_did_you_hear: A friend\n")
    (root / "config" / "config.yaml").write_text(yaml.safe_dump({
        "ai": {"api_key": "sk-plain-secret"}, "notify": {"ntfy": {"topic": "my-private-topic"}},
        "dashboard": {"password": "dpapi:v1:c2VhbGVk"}}))
    for f in ("guidance.md", "companies.yaml"):
        (root / "config" / f).write_text("" if f.endswith(".md") else "companies: []\n")
    c = make_config({"ai": {"engine": "mock"},
                     "paths": {k: str(root / "config" / v) for k, v in
                               {"profile": "profile.yaml", "answers": "answers.yaml", "guidance": "guidance.md",
                                "companies": "companies.yaml", "areas": "areas.yaml", "variants": "variants.yaml",
                                "equity": "equity.yaml"}.items()} | {"data": str(root / "data")}})
    type(c).root = property(lambda self: Path(self["paths"]["data"]).parent)
    db.init(c.db_path)
    return c


@pytest.fixture()
def a(tmp_path, monkeypatch):
    monkeypatch.setattr(type(make_config({})), "root", type(make_config({})).root)
    c = home(tmp_path, "a")
    job_id = pipeline.add_manual(c, "https://example.com/1", "Acme", "Solutions Engineer", "Remote - US", DESC)
    Worker(c, engine=MockEngine(c)).drain()
    db.kv_set("session:abc", {"user": "owner"})
    c.job_id = job_id
    return c


def facts():
    return {"jobs": db.scalar("SELECT COUNT(*) FROM jobs"), "packets": db.scalar("SELECT COUNT(*) FROM packets"),
            "events": db.scalar("SELECT COUNT(*) FROM events")}


def test_an_archive_has_a_manifest_checksums_and_no_plain_secrets(a):
    path = bk.make(a)
    assert private_file(path) and not list(path.parent.glob(".*.partial"))
    m = bk.read_manifest(path)
    assert m["format"] == "headstart-backup" and m["version"] == 2 and m["database"]["integrity"] == "ok"
    assert m["database"]["counts"]["jobs"] == 1 and m["database"]["counts"]["packets"] == 1
    names = {f["path"] for f in m["files"]}
    assert "data/headstart.db" in names and "config/profile.yaml" in names
    assert any(n.startswith("data/packets/") for n in names)
    assert set(m["secrets_left_out"]) == {"ai.api_key", "notify.ntfy.topic"}
    with tarfile.open(path) as tar:
        cfg_text = tar.extractfile("config/config.yaml").read().decode()
    assert "sk-plain-secret" not in cfg_text and "my-private-topic" not in cfg_text
    assert "dpapi:v1:c2VhbGVk" in cfg_text                     # sealed to this computer: kept, useless elsewhere
    d = bk.list_all(a)[0]
    assert d["jobs"] == 1 and d["format"] == 2


def test_a_backup_during_live_writes_is_consistent(a, monkeypatch):
    monkeypatch.setattr(db, "kv_set", lambda *args: None)       # the note would wait on the open write below
    other = sqlite3.connect(str(a.db_path))                     # another process writing, WAL not checkpointed
    other.execute("INSERT INTO kv (k, v) VALUES ('committed', '1')")
    other.commit()
    other.execute("BEGIN")
    other.execute("INSERT INTO kv (k, v) VALUES ('uncommitted', '1')")
    path = bk.make(a)
    other.rollback()
    other.close()
    with tarfile.open(path) as tar, tar.extractfile("data/headstart.db") as f:
        snap = Path(a.data_dir / "snap.db")
        snap.write_bytes(f.read())
    c = sqlite3.connect(snap)
    keys = {r[0] for r in c.execute("SELECT k FROM kv")}
    assert "committed" in keys and "uncommitted" not in keys
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_same_device_restore_keeps_everything_and_signs_everyone_out(a):
    before = facts()
    path = bk.make(a)
    db.kv_set("marker", "after the backup")
    pipeline.add_manual(a, "https://example.com/2", "Beta", "Sales Engineer", "Remote - US", DESC)
    out = bk.restore(path, a)
    assert facts() == {**before, "events": facts()["events"]} and db.kv_get("marker") is None
    assert out["sessions_cleared"] >= 1 and db.kv_get("session:abc") is None
    assert out["restored"][:2] == ["database", "packets"] and Path(out["previous"]).exists()
    p = db.latest_packet(a.job_id)
    assert all(Path(v).exists() for k, v in p["files"].items() if k.endswith(("_pdf", "_docx")) and v)


def test_a_restore_into_another_folder_remaps_and_can_rebuild_files(a, tmp_path):
    path = bk.make(a)
    b = home(tmp_path, "b")                                       # a new computer, a different data folder
    out = bk.restore(path, b)
    assert out["remapped"] >= 1
    p = db.latest_packet(a.job_id)
    files = [v for k, v in p["files"].items() if k.endswith(("_pdf", "_docx")) and v]
    assert files and all(v.startswith(str(b.data_dir)) and Path(v).exists() for v in files)
    for f in files:
        Path(f).unlink()                                         # even without the files, they are rebuilt
    again = render.ensure_rendered(p["id"], b)
    assert Path(again["resume_docx"]).exists()
    assert set(out["secrets_left_out"]) == {"ai.api_key", "notify.ntfy.topic"}


def test_a_secret_sealed_on_another_computer_reads_as_blank_not_an_error(a, tmp_path):
    from headstart import secretbox
    path = bk.make(a)
    b = home(tmp_path, "b")
    bk.restore(path, b, with_config=True)
    restored = yaml.safe_load((b.root / "config" / "config.yaml").read_text())
    assert restored["ai"]["api_key"] == ""                          # left out: re-enter it
    assert secretbox.unseal(restored)["dashboard"]["password"] in ("", None)   # sealed elsewhere: blank here


@pytest.mark.parametrize("damage", ["truncated", "checksum", "corrupt_db", "foreign", "traversal"])
def test_a_damaged_archive_changes_nothing(a, tmp_path, damage):
    path = bk.make(a)
    bad = tmp_path / f"bad-{damage}.tar.gz"
    if damage == "truncated":
        bad.write_bytes(path.read_bytes()[: path.stat().st_size // 2])
    else:
        work = tmp_path / "work"
        with tarfile.open(path) as tar:
            tar.extractall(work, filter="data")
        if damage == "checksum":
            (work / "config" / "profile.yaml").write_text("tampered: true\n")
        elif damage == "corrupt_db":
            raw = bytearray((work / "data/headstart.db").read_bytes())
            raw[4096:len(raw) - 4096] = b"\xff" * (len(raw) - 8192)      # every page but the first and last
            (work / "data/headstart.db").write_bytes(bytes(raw))
            m = json.loads((work / "manifest.json").read_text())
            m["files"] = [f for f in m["files"] if f["path"] != "data/headstart.db"]
            (work / "manifest.json").write_text(json.dumps(m))
        with tarfile.open(bad, "w:gz") as tar:
            for f in sorted(work.rglob("*")):
                if f.is_file():
                    tar.add(f, arcname=f.relative_to(work).as_posix())
            if damage == "foreign":
                extra = tmp_path / "evil.sh"
                extra.write_text("echo hi")
                tar.add(extra, arcname="scripts/evil.sh")
            if damage == "traversal":
                extra = tmp_path / "x.txt"
                extra.write_text("x")
                tar.add(extra, arcname="../outside.txt")
    before = facts()
    db.kv_set("still-here", "yes")
    with pytest.raises(bk.RestoreError):
        bk.restore(bad, a)
    db.init(a.db_path)
    assert facts()["jobs"] == before["jobs"] and db.kv_get("still-here") == "yes"
    assert not list(a.root.glob(".restore-staging-*")) and not (a.root / bk.MARKER).exists()
    assert not (tmp_path / "outside.txt").exists()


def test_a_failure_part_way_puts_the_previous_data_back(a):
    path = bk.make(a)
    db.kv_set("current", "keep me")
    for when in ("aside", "activate"):
        with pytest.raises(bk.RestoreError) as e:
            bk.restore(path, a, _fail_after=when)
        assert "put back as it was" in str(e.value)
        db.init(a.db_path)
        assert db.kv_get("current") == "keep me" and not (a.root / bk.MARKER).exists()


def test_a_crash_mid_restore_is_rolled_back_at_the_next_start(a):
    path = bk.make(a)
    db.kv_set("current", "keep me")

    class Crash(BaseException):
        pass
    import headstart.backup as mod
    real = mod._move
    calls = {"n": 0}

    def crashing_move(src, dst):
        calls["n"] += 1
        if calls["n"] == 4:                                       # some of the current data moved aside, not all
            raise Crash()
        real(src, dst)
    mod._move = crashing_move
    try:
        bk.stage                                                # noqa: B018 (keeps the import obvious)
        with pytest.raises(Crash):
            # a crash is not an exception the restore can handle: simulate the process dying by skipping rollback
            _restore_without_rollback(path, a)
    finally:
        mod._move = real
    assert (a.root / bk.MARKER).exists()
    note = bk.recover(a)                                          # what the next start runs first
    assert "put back exactly as it was" in note and not (a.root / bk.MARKER).exists()
    db.init(a.db_path)
    assert db.kv_get("current") == "keep me"


def _restore_without_rollback(path, cfg):
    """bk.restore up to the point of the crash, without its rollback (a killed process runs no except block)."""
    import headstart.backup as mod
    staging = cfg.root / ".restore-staging-crash"
    previous = cfg.root / "restore-previous-crash"
    staging.mkdir()
    mod.stage(path, staging)
    info = {"staging": str(staging), "previous": str(previous), "with_config": False, "step": "moving-aside",
            "moved_in": []}
    (cfg.root / mod.MARKER).write_text(json.dumps(info))
    db.close()
    previous.mkdir()
    for live, name in mod._targets(cfg, False):
        if live.exists():
            mod._move(live, previous / name)
    info["step"] = "activating"
    for live, name in mod._targets(cfg, False):
        if (staging / name).exists():
            mod._move(staging / name, live)


def test_undo_puts_back_what_the_restore_replaced(a):
    path = bk.make(a)
    db.kv_set("newer", "work done after the backup")
    bk.restore(path, a)
    assert db.kv_get("newer") is None
    assert "Put back" in bk.undo(a)
    assert db.kv_get("newer") == "work done after the backup"


def test_an_archive_from_before_manifests_still_restores(a, tmp_path):
    old = tmp_path / "headstart-20261101-020000.tar.gz"
    snap = tmp_path / "old.db"
    src = sqlite3.connect(str(a.db_path))
    dst = sqlite3.connect(str(snap))
    src.backup(dst)
    src.close()
    dst.close()
    with tarfile.open(old, "w:gz") as tar:
        tar.add(snap, arcname="data/headstart.db")
    out = bk.restore(old, a)
    assert out["format"] == 1 and "database" in out["restored"]


def test_the_cli_restores_without_the_dashboard(a, monkeypatch):
    from click.testing import CliRunner
    from headstart import cli
    path = bk.make(a)
    monkeypatch.setattr(cli, "_daemon_running", lambda: False)
    monkeypatch.setattr(cli, "load_config", lambda *args, **kw: a)
    r = CliRunner().invoke(cli.main, ["restore", "--list"], obj={"cfg": a})
    assert path.name in r.output and "1 roles" in r.output
    r = CliRunner().invoke(cli.main, ["restore", str(path)], input="y\n", obj={"cfg": a})
    assert r.exit_code == 0, r.output
    assert "Restored: database" in r.output and "--undo" in r.output and "ai.api_key" in r.output



def test_restore_remaps_windows_paths_stored_as_json(a):
    """A Windows data folder's backslashes are doubled inside the stored JSON, so remapping cannot be a SQL LIKE."""
    old, new = "C:\\Users\\sam\\AppData\\Local\\Headstart\\data", "D:\\Headstart\\data"
    p = db.latest_packet(a.job_id)
    db.update("packets", p["id"], {"files": {"resume_docx": old + "\\packets\\x\\resume.docx", "font_size": 10.5,
                                             "letter_docx": "E:\\elsewhere\\letter.docx"}})
    assert bk.remap_files(old, new) == 1
    assert db.packet(p["id"])["files"] == {"resume_docx": new + "\\packets\\x\\resume.docx", "font_size": 10.5,
                                           "letter_docx": "E:\\elsewhere\\letter.docx"}
    assert bk.remap_files(old, new) == 0                                  # nothing left to change
