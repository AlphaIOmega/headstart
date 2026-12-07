"""The Windows packaging stays consistent with the code: dependency lists, lock files, version, the
PyInstaller spec's data folders, the installer's names, and the CI workflow's supply-chain rules."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WIN = ROOT / "packaging" / "windows"


def _name(req: str) -> str:
    return re.split(r"[<>=!~;\[ ]", req.strip(), maxsplit=1)[0].lower().replace("_", "-")


def _in_blocks() -> list[list[str]]:
    """requirements.in, split into its comment-separated blocks of package lines."""
    blocks, cur = [], []
    for line in (WIN / "requirements.in").read_text().splitlines():
        if line.startswith("#"):
            if cur:
                blocks.append(cur)
                cur = []
        elif line.strip():
            cur.append(line.strip())
    if cur:
        blocks.append(cur)
    return blocks


def _locked(path: Path) -> dict[str, str]:
    """name -> the pinned requirement block, from a uv/pip-compile lock file."""
    out, cur = {}, None
    for line in path.read_text().splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)==(\S+)", line)
        if m:
            cur = m.group(1).lower().replace("_", "-")
            out[cur] = line
        elif cur and line.strip().startswith("--hash="):
            out[cur] += "\n" + line
    return out


@pytest.fixture(scope="module")
def pyproject():
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_requirements_in_matches_pyproject(pyproject):
    blocks = _in_blocks()
    assert sorted(_name(r) for r in blocks[0]) == sorted(_name(r) for r in pyproject["project"]["dependencies"])
    assert sorted(blocks[1]) == sorted(pyproject["project"]["optional-dependencies"]["windows"])


@pytest.mark.parametrize("lock", ["requirements.lock", "requirements-linux-ci.lock", "build-tools.lock"])
def test_every_locked_package_is_pinned_with_hashes(lock):
    locked = _locked(WIN / lock)
    assert locked
    for name, block in locked.items():
        assert "--hash=sha256:" in block, f"{lock}: {name} has no hash"


def test_locks_cover_every_requirement():
    wanted = {_name(r) for block in _in_blocks() for r in block}
    for lock in ("requirements.lock", "requirements-linux-ci.lock"):
        missing = wanted - set(_locked(WIN / lock))
        assert not missing, f"{lock} is missing {missing}: run the uv pip compile line in requirements.in"
    assert "setuptools" in _locked(WIN / "build-tools.lock")


def test_windows_lock_has_the_app_and_build_pieces():
    locked = _locked(WIN / "requirements.lock")
    for name in ("pywebview", "pythonnet", "pystray", "pillow", "pyinstaller", "pyinstaller-hooks-contrib"):
        assert name in locked


def test_version_is_one_number_everywhere(pyproject):
    from headstart import __version__
    assert __version__ == pyproject["project"]["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)


def test_spec_data_folders_exist():
    spec = (WIN / "headstart.spec").read_text()
    folders = re.findall(r'ROOT / "([^"]+)"\), "', spec)
    assert len(folders) >= 5
    for f in folders:
        assert (ROOT / f).is_dir() and any((ROOT / f).iterdir()), f
    for asset in ("headstart.ico", "headstart.png", "tray.png"):
        assert (ROOT / "headstart/desktop/assets" / asset).is_file()
    assert '("X utf8", None, "OPTION")' in spec and spec.count("options,") == 2
    assert "upx=True" not in spec
    assert '"tzdata"' in spec, "Windows has no time-zone database; the bundle must carry tzdata"


def test_installer_uses_the_apps_own_names():
    from headstart.desktop import shell
    iss = (WIN / "headstart.iss").read_text()
    winapi_src = (ROOT / "headstart/desktop/winapi.py").read_text()

    def define(name):
        return re.search(rf'^#define {name} "([^"]*)"', iss, re.M).group(1)

    assert define("ShellMutex") == shell.MUTEX
    assert define("AppUserModelID") == shell.APP_ID
    assert define("AppName") == re.search(r'^RUN_NAME = "([^"]+)"', winapi_src, re.M).group(1)
    assert define("WebView2Client") in winapi_src
    assert re.fullmatch(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}", define("AppGuid"))
    assert define("AppGuid") in (WIN / "test-install.ps1").read_text()


def test_installer_stays_per_user_and_keeps_data():
    iss = (WIN / "headstart.iss").read_text()
    assert re.search(r"^PrivilegesRequired=lowest$", iss, re.M)
    assert not re.search(r"^PrivilegesRequiredOverridesAllowed=\S", iss, re.M)
    assert "DefaultDirName={localappdata}\\Programs\\" in iss
    # Only the program's own _internal folder is deleted on install; data is deleted only when asked.
    deletes = re.findall(r"^Type: filesandordirs; Name: \"([^\"]+)\"", iss, re.M)
    assert deletes == ["{app}\\_internal"]
    assert "MB_DEFBUTTON2" in iss and "not UninstallSilent()" in iss
    for flag in ("--quit", "--remove-firewall-rules"):
        assert f'Parameters: "{flag}"' in iss
        assert flag in (ROOT / "headstart/desktop/main.py").read_text()


@pytest.mark.parametrize("workflow", ["windows.yml", "macos.yml"])
def test_workflow_pins_actions_and_keeps_the_token_read_only(workflow):
    text = (ROOT / ".github/workflows" / workflow).read_text()
    wf = yaml.safe_load(text)
    on = wf.get("on", wf.get(True))                  # YAML 1.1 reads a bare `on:` key as True
    assert "pull_request_target" not in on and "workflow_run" not in on
    assert wf["permissions"] == {"contents": "read"}
    for name, job in wf["jobs"].items():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), f"{name}: unpinned {step['uses']}"
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False
            # Untrusted event text must reach a shell through env:, never pasted into the script.
            assert "${{ github.event" not in step.get("run", "") and "${{ github.head_ref" not in step.get("run", "")
        if name != "release":
            assert "permissions" not in job, f"{name} must not widen the token"
    release = wf["jobs"]["release"]
    assert release["if"].startswith("startsWith(github.ref, 'refs/tags/v')")
    assert "bash packaging/release-draft.sh" in release["steps"][-1]["run"]
    # Nothing reaches a draft release unless every other job (all tests, every build) passed first.
    def upstream(job):
        needs = wf["jobs"][job].get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        return set(needs).union(*(upstream(n) for n in needs))
    assert upstream("release") == set(wf["jobs"]) - {"release"}
    # Both workflows add to one draft; a shared group makes them take turns editing it.
    assert release["concurrency"] == {"group": "release-${{ github.ref_name }}", "cancel-in-progress": False}
    # Secrets appear only in a step's env (never pasted into a script), and never on pull requests.
    for name, job in wf["jobs"].items():
        for step in job["steps"]:
            assert "secrets." not in step.get("run", "")
            for value in (step.get("env") or {}).values():
                if "secrets." in str(value):
                    assert step.get("if") == "github.event_name != 'pull_request'" or \
                        "github.event_name != 'pull_request' && secrets." in str(value), f"{name}: {step.get('name')}"


def test_release_script_only_makes_drafts():
    script = (ROOT / "packaging/release-draft.sh").read_text()
    code = "\n".join(l for l in script.splitlines() if not l.lstrip().startswith("#"))
    assert "gh release create" in code and "--draft" in code
    assert 'already published; not changing it' in code
    code = code.replace("already published; not changing it", "")
    assert "--draft=false" not in code and "--latest" not in code and "publish" not in code.lower()
    assert "set -euo pipefail" in code


def test_build_output_is_not_committed():
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    for entry in ("build/", "dist/"):
        assert entry in ignored


def test_mit_license_ships_with_the_program(pyproject):
    text = (ROOT / "LICENSE").read_text()
    assert text.startswith("MIT License") and "WITHOUT WARRANTY OF ANY KIND" in text
    assert pyproject["project"]["license"] == "MIT" and pyproject["project"]["license-files"] == ["LICENSE"]
    assert 'Source: "..\\..\\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"' in (WIN / "headstart.iss").read_text()
    assert '"LICENSE.txt"' in (WIN / "test-install.ps1").read_text()
