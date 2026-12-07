"""tools/public_tree.py: the public copy is an allow-list, and a planted personal value stops it."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("public_tree", ROOT / "tools" / "public_tree.py")
public_tree = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(public_tree)


def test_public_files_leave_caches_data_and_build_output_behind():
    files = {f.as_posix() for f in public_tree.public_files()}
    assert {"README.md", "LICENSE", "pyproject.toml", "headstart/__init__.py", "tools/public_tree.py",
            ".github/workflows/windows.yml", "packaging/windows/headstart.iss"} <= files
    for f in files:
        parts = set(Path(f).parts)
        assert not parts & {"__pycache__", "data", "config", "dist", "build", ".venv"}, f
        assert not f.endswith((".pyc", ".db", ".log")) and ".egg-info" not in f, f


def test_build_info_is_written_blank(tmp_path):
    public_tree.copy_tree([Path("headstart/desktop/build_info.py")], tmp_path)
    assert (tmp_path / "headstart/desktop/build_info.py").read_text() == public_tree.BLANK_BUILD_INFO


def test_a_planted_value_is_found_in_text_and_in_paths(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("line one\nwritten by Quillon Vantreese\n")
    (tmp_path / "docs" / "vantreese-notes.md").write_text("nothing here\n")
    look_for = [("Quillon Vantreese", "your name", False), ("vantreese", "part of your name", False)]
    hits = public_tree.scan(tmp_path, [Path("docs/a.md"), Path("docs/vantreese-notes.md")], look_for)
    assert ("docs/a.md", 2, "your name") in hits
    assert any(name == "docs/vantreese-notes.md" and "path" in kind for name, _, kind in hits)


def test_refuses_without_a_profile_or_into_a_used_folder(tmp_path, capsys):
    live = tmp_path / "live"
    assert public_tree.main(["--live", str(live), "--out", str(tmp_path / "out")]) == 2
    (live / "config").mkdir(parents=True)
    (live / "config" / "profile.yaml").write_text(yaml.safe_dump({"identity": {"name": "Quillon Vantreese"}}))
    used = tmp_path / "used"
    used.mkdir()
    (used / "x").write_text("x")
    assert public_tree.main(["--live", str(live), "--out", str(used)]) == 2
    assert public_tree.main(["--live", str(live), "--out", str(ROOT / "public")]) == 2
    assert (used / "x").exists() and not (ROOT / "public").exists()


def _live_career(tmp_path):
    live = tmp_path / "live"
    (live / "config").mkdir(parents=True)
    (live / "config" / "profile.yaml").write_text(yaml.safe_dump({
        "identity": {"name": "Quillon Vantreese"},
        "experiences": [{"bullets": [{"text": "Rebuilt the harbour tide-gauge network across nine piers in 2019."}]}]}))
    (live / "config" / "config.yaml").write_text(yaml.safe_dump({
        "target": {"background": "comes to marine data from years of fixing salt-damaged sensors by hand"},
        "search": {"areas": [{"name": "Lighthouse Coast", "match": ["harbourtown"]}],
                   "salary": {"floor": 81000, "target": 93000}}}))
    return live


def test_a_borrowed_career_line_is_caught_without_any_name(tmp_path):
    runs, exact = public_tree.career_phrases(_live_career(tmp_path))
    text = ('PROFILE = {"bullets": ["Rebuilt the harbour tide-gauge network across nine piers."]}\n'
            "background = 'from years of fixing salt-damaged sensors'\n")
    hits = public_tree.phrase_hits("tests/conftest.py", text, runs, exact)
    kinds = {(line, kind.split(" (")[0]) for _, line, kind in hits}
    assert (1, "a line from your career bank") in kinds and (2, "your search's own words") in kinds
    assert public_tree.phrase_hits("x.py", "Rebuilt the network.\nfixing sensors\n", runs, exact) == []


def test_area_names_and_two_salary_figures_are_caught_but_one_round_number_is_not(tmp_path):
    runs, exact = public_tree.career_phrases(_live_career(tmp_path))
    assert public_tree.phrase_hits("t.py", "area = 'Lighthouse Coast'\n", runs, exact)
    assert public_tree.phrase_hits("t.py", "assert pay(81000) == 'ok'\n", runs, exact) == []
    hits = public_tree.phrase_hits("t.py", "floor = 81000\ntarget = '$93k'\n", runs, exact)
    assert {line for _, line, _ in hits} == {1, 2} and all(k == public_tree.SALARY_KIND for _, _, k in hits)
