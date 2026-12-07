"""The Mac packaging stays consistent with the code: dependency list and lock, the PyInstaller spec, the
entitlements (the fewest the build needs), the minimum macOS, and the names the Swift app, the engine and
the scripts must agree on (bundle id, Keychain item, signing identity)."""
from __future__ import annotations

import plistlib
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MAC = ROOT / "packaging" / "macos"
SWIFT = MAC / "Sources"


def _name(req: str) -> str:
    return re.split(r"[<>=!~;\[ ]", req.strip(), maxsplit=1)[0].lower().replace("_", "-")


def _in_blocks() -> list[list[str]]:
    blocks, cur = [], []
    for line in (MAC / "requirements.in").read_text().splitlines():
        if line.startswith("#"):
            if cur:
                blocks.append(cur)
                cur = []
        elif line.strip():
            cur.append(line.strip())
    if cur:
        blocks.append(cur)
    return blocks


def _locked() -> dict[str, str]:
    out, cur = {}, None
    for line in (MAC / "requirements.lock").read_text().splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)==(\S+)", line)
        if m:
            cur = m.group(1).lower().replace("_", "-")
            out[cur] = line
        elif cur and line.strip().startswith("--hash="):
            out[cur] += "\n" + line
    return out


def _plist(path: Path) -> dict:
    return plistlib.loads(path.read_bytes())


@pytest.fixture(scope="module")
def pyproject():
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_requirements_in_matches_pyproject(pyproject):
    first = _in_blocks()[0]
    assert sorted(_name(r) for r in first) == sorted(_name(r) for r in pyproject["project"]["dependencies"])


def test_lock_pins_every_package_with_hashes():
    locked = _locked()
    assert len(locked) > 20
    for name, block in locked.items():
        assert "--hash=sha256:" in block, f"{name} has no hash"
    wanted = {_name(r) for block in _in_blocks() for r in block}
    missing = wanted - set(locked)
    assert not missing, f"requirements.lock is missing {missing}: run the uv pip compile line in requirements.in"
    for name in ("pyinstaller", "pyinstaller-hooks-contrib", "playwright", "pytest"):
        assert name in locked
    # Nothing Windows-only sneaks into the Mac build.
    for name in ("pywebview", "pythonnet", "pystray", "pillow", "pywin32"):
        assert name not in locked


def test_spec_bundles_the_pages_and_leaves_windows_out():
    spec = (MAC / "engine.spec").read_text()
    folders = re.findall(r'ROOT / "([^"]+)"\), "', spec)
    assert len(folders) >= 3
    for f in folders:
        assert (ROOT / f).is_dir() and any((ROOT / f).iterdir()), f
    assert '("X utf8", None, "OPTION")' in spec
    assert "upx=True" not in spec and "console=True" in spec
    assert '"tzdata"' in spec
    for mod in ("headstart.desktop.winapi", "headstart.desktop.firewall", "pystray", "webview"):
        assert f'"{mod}"' in spec.split("excludes =", 1)[1].split("]", 1)[0], mod
    assert (ROOT / "headstart/desktop/assets/headstart.icns").read_bytes()[:4] == b"icns"


def test_entitlements_are_the_fewest_needed():
    assert _plist(MAC / "app.entitlements") == {}
    assert _plist(MAC / "engine.entitlements") == {"com.apple.security.cs.disable-library-validation": True}
    assert _plist(MAC / "node.entitlements") == {"com.apple.security.cs.allow-jit": True}
    build = (MAC / "build.sh").read_text()
    assert "--options runtime" in build                      # Hardened Runtime on every signed file
    for forbidden in ("allow-unsigned-executable-memory", "allow-dyld-environment-variables",
                      "get-task-allow", "disable-executable-page-protection"):
        for f in MAC.glob("*.entitlements"):
            assert forbidden not in f.read_text(), f"{f.name}: {forbidden}"


def test_minimum_macos_is_one_number_everywhere():
    info = (MAC / "Info.plist.in").read_text()
    minimum = re.search(r"<key>LSMinimumSystemVersion</key><string>([\d.]+)</string>", info).group(1)
    assert minimum == "13.5"                                 # Playwright's bundled Node needs 13.5
    assert f'MIN_MACOS="{minimum}"' in (MAC / "build.sh").read_text()
    assert ".macOS(.v13)" in (MAC / "Package.swift").read_text()
    assert f"macOS {minimum}" in (ROOT / "docs/mac-app-design.md").read_text()


def test_info_plist_template_is_a_menu_bar_app():
    text = (MAC / "Info.plist.in").read_text()
    info = _plist_from_template(text)
    assert info["LSUIElement"] is True
    assert info["CFBundleExecutable"] == "Headstart"
    assert info["CFBundleIdentifier"] == "io.github.alphaiomega.headstart"
    assert "NSLocalNetworkUsageDescription" in info
    for placeholder in ("@VERSION@", "@REPO@", "@COMMIT@"):
        assert placeholder in text and placeholder in (MAC / "build.sh").read_text()


def _plist_from_template(text: str) -> dict:
    return plistlib.loads(text.replace("@VERSION@", "1.2.3").replace("@REPO@", "o/r").replace("@COMMIT@", "abc").encode())


def test_names_agree_between_swift_python_and_scripts():
    bundle_id = _plist_from_template((MAC / "Info.plist.in").read_text())["CFBundleIdentifier"]
    support = (SWIFT / "Headstart/Support.swift").read_text()
    assert f'?? "{bundle_id}"' in support
    assert f'BUNDLE_ID="{bundle_id}"' in (MAC / "test-app.sh").read_text()
    assert bundle_id in (ROOT / "packaging/macos/designated-requirement.txt").read_text()

    service = "Headstart settings key"
    assert f'"{service}"' in support
    assert f'service: String = "{service}", account: String = "v1"' in (SWIFT / "HeadstartCore/SettingsKey.swift").read_text()
    assert f'"{service}"' in (ROOT / "headstart/desktop/cli_entry.py").read_text()
    assert f'service: str = "{service}", account: str = "v1"' in (ROOT / "headstart/desktop/macsecrets.py").read_text()

    identity = "Headstart Self-Signed Code Signing"
    assert f'NAME="{identity}"' in (MAC / "make-signing-identity.sh").read_text()
    build = (MAC / "build.sh").read_text()
    assert f'IDENTITY_NAME="{identity}"' in build
    # codesign on macOS 15 sees only keychains on the search list; the original list is put back on exit
    assert 'security list-keychains -d user -s "$KC"' in build
    assert 'security list-keychains -d user -s ${KC_LIST[@]+"${KC_LIST[@]}"}' in build


def test_release_signature_is_pinned():
    dr = (MAC / "designated-requirement.txt").read_text()
    assert re.fullmatch(r'designated => identifier "[\w.]+" and certificate root = H"[0-9a-f]{40}"\n', dr)
    assert 'cmp -s "$OUT/designated-requirement.txt" "$MAC/designated-requirement.txt"' in (MAC / "build.sh").read_text()


def test_no_signing_secret_or_build_output_in_the_tree():
    for pattern in ("*.p12", "*.pfx", "*.keychain-db", "*.password", "*.cer", "*.pem", "*.key"):
        found = [p for p in ROOT.rglob(pattern)
                 if not {".venv", "build", ".git", "node_modules"} & set(p.relative_to(ROOT).parts)]
        assert not found, found
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    assert "build/" in ignored


def test_scripts_are_strict_bash():
    for script in ("build.sh", "test-app.sh", "make-signing-identity.sh"):
        text = (MAC / script).read_text()
        assert text.startswith("#!/bin/bash\n"), script
        assert "set -euo pipefail" in text, script
    assert (ROOT / "packaging/release-draft.sh").read_text().startswith("#!/bin/bash\n")
