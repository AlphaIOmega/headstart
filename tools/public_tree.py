"""Make the files for the public repository from this folder, then prove nothing personal is in them.

  python tools/public_tree.py --live ../headstart --out ../headstart-public

1. Copies an allow-list (the program, tests, docs, packaging, CI, this tool) into --out, which must be new
   or empty. Caches, build output, data, settings and anything not on the list stay behind.
   headstart/desktop/build_info.py is written blank (the build stamps it).
2. Reads the owner's live install (--live, read only) for what must never be published: name and its
   parts, email, phone, profile links, city, employers, schools, long form answers, every secret in the
   settings, the home-folder path (headstart.share.needles), plus any words in HEADSTART_PRIVATE_WORDS
   (comma-separated).
3. Also reads the owner's career story for phrases: every five-word run from the career bank (profile.yaml:
   positioning, experiences, stories, facts), the search's own words (config.yaml target.*), long form
   answers, plus the area names and salary figures. A test or example that borrows the owner's real lines
   is caught even when it holds no name or contact detail.
4. Scans every copied file's text and path. On any hit it prints the file, line and kind (never the
   value itself), deletes --out, and exits 1.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

ALLOW_FILES = ("README.md", "LICENSE", "pyproject.toml", "setup.sh", "setup.ps1", "setup.cmd", ".gitignore",
               ".gitattributes")
ALLOW_DIRS = ("headstart", "tests", "docs", "packaging", ".github", "tools")
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".venv", ".venv-build", "data", "config", "dist", "build",
              "graphify-out", ".mypy_cache", ".ruff_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".log", ".db", ".sqlite", ".sqlite3", ".bak", ".tmp"}
SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
BINARY_SUFFIXES = {".png", ".ico", ".icns", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".docx", ".zip"}
BLANK_BUILD_INFO = '"""Written by packaging/windows/stamp.py at build time."""\nREPO = \'\'\nCOMMIT = \'\'\n'
MIN_NEEDLES = 5          # fewer means the live install has no profile, and the scan would prove nothing
PHRASE_WORDS = 5         # a run this long from the owner's own lines is theirs, not a coincidence
MIN_PHRASES = 50
SALARY_KIND = "your salary figures"   # one round number is anyone's; two of the owner's in one file are theirs


def public_files(root: Path = ROOT) -> list[Path]:
    """Every file that goes public, relative to root."""
    out = [Path(f) for f in ALLOW_FILES if (root / f).is_file()]
    for d in ALLOW_DIRS:
        for p in sorted((root / d).rglob("*")):
            rel = p.relative_to(root)
            if (not p.is_file() or p.is_symlink() or set(rel.parts) & SKIP_PARTS
                    or any(part.endswith(".egg-info") for part in rel.parts)
                    or p.suffix.lower() in SKIP_SUFFIXES or p.name in SKIP_NAMES):
                continue
            out.append(rel)
    return out


def copy_tree(files: list[Path], out: Path, root: Path = ROOT) -> None:
    for rel in files:
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest)
    info = out / "headstart/desktop/build_info.py"
    if info.parent.is_dir():
        info.write_text(BLANK_BUILD_INFO, encoding="utf-8")


def load_needles(live: Path) -> list[tuple[str, str, bool]]:
    """What must not be published, from the owner's live install (read only)."""
    os.environ["HEADSTART_HOME"] = str(live)
    os.environ.pop("HEADSTART_CONFIG", None)
    sys.path.insert(0, str(ROOT))
    from headstart import share
    from headstart.config import load_config
    found = share.needles(load_config())
    for word in (os.environ.get("HEADSTART_PRIVATE_WORDS") or "").split(","):
        if len(word.strip()) >= 3:
            found.append((word.strip(), "a word from HEADSTART_PRIVATE_WORDS", True))
    return found


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9$%]+", text.lower().replace("'", ""))


def _runs(text: str, n: int = PHRASE_WORDS) -> set[str]:
    w = _words(text)
    return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}


def _strings(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)
    elif isinstance(node, str):
        yield node


def career_phrases(live: Path) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """(five-word run -> where it came from, [(exact word, kind)]) from the owner's career story (read only)."""
    def load(name):
        p = live / "config" / name
        return (yaml.safe_load(p.read_text(encoding="utf-8")) or {}) if p.is_file() else {}

    runs: dict[str, str] = {}
    profile = load("profile.yaml")
    for key, value in profile.items():
        if key != "identity":                                   # the identity is in share.needles already
            for s in _strings(value):
                for r in _runs(s):
                    runs.setdefault(r, f"a line from your career bank (profile.yaml {key})")
    cfg = load("config.yaml")
    for s in _strings(cfg.get("target") or {}):
        for r in _runs(s):
            runs.setdefault(r, "your search's own words (config.yaml target)")
    for s in _strings(load("answers.yaml")):
        if len(s) >= 60:
            for r in _runs(s):
                runs.setdefault(r, "one of your long form answers")

    exact: list[tuple[str, str]] = []
    search = cfg.get("search") or {}
    names = [a.get("name") for a in search.get("areas") or [] if isinstance(a, dict)]
    names += list((load("areas.yaml").get("areas") or {}).keys())
    exact += [(n, "one of your area names") for n in names if isinstance(n, str) and len(n) >= 4]
    for v in (search.get("salary") or {}).values():
        if isinstance(v, int) and v >= 10000:
            for form in (str(v), f"{v:,}", f"${v // 1000}k", f"${v // 1000}K"):
                exact.append((form, f"{SALARY_KIND} ({v})"))
    return runs, exact


def phrase_hits(name: str, text: str, runs: dict[str, str], exact: list[tuple[str, str]]) -> list[tuple[str, int, str]]:
    hits = []
    lines = text.splitlines()
    found = _runs(text) & runs.keys()
    for r in sorted(found):
        line = next((i for i, l in enumerate(lines, 1) if r.split()[0] in _words(l) and r in " ".join(
            _words(" ".join(lines[i - 1:i + 2])))), 0)
        hits.append((name, line, runs[r]))
    pay = []
    for word, kind in exact:
        pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(word) + r"(?![A-Za-z0-9])", re.I)
        found = [(name, i, kind) for i, l in enumerate(lines, 1) if pat.search(l)]
        (pay if kind.startswith(SALARY_KIND) else hits).extend(found)
    if len({kind for _, _, kind in pay}) >= 2:
        hits += [(n, i, SALARY_KIND) for n, i, _ in pay]
    return hits


def scan(out: Path, files: list[Path], look_for, runs=None, exact=()) -> list[tuple[str, int, str]]:
    from headstart import share
    hits = []
    for rel in files:
        name = rel.as_posix()
        hits += [(name, 0, f"{kind} (in the file's path)") for _, _, kind in share.scan_text(name, name, look_for)]
        if rel.suffix.lower() in BINARY_SUFFIXES:
            continue
        text = (out / rel).read_text(encoding="utf-8", errors="replace")
        hits += share.scan_text(name, text, look_for)
        if runs is not None and not name.startswith("headstart/packs/"):    # the starter pack is published on purpose
            hits += phrase_hits(name, text, runs, exact)
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--live", required=True, type=Path, help="the owner's live install (read only)")
    ap.add_argument("--out", required=True, type=Path, help="new or empty folder for the public files")
    a = ap.parse_args(argv)
    live, out = a.live.resolve(), a.out.resolve()
    if not (live / "config" / "profile.yaml").is_file():
        print(f"no profile at {live / 'config'}: nothing to check against", file=sys.stderr)
        return 2
    if out == ROOT or ROOT in out.parents or out in ROOT.parents or live == out or live in out.parents:
        print("--out must be a separate folder, outside this project and the live install", file=sys.stderr)
        return 2
    if out.exists() and any(out.iterdir()):
        print(f"{out} is not empty; give a new folder", file=sys.stderr)
        return 2

    look_for = load_needles(live)
    if len(look_for) < MIN_NEEDLES:
        print(f"only {len(look_for)} private values found in the live install; refusing to vouch for the copy",
              file=sys.stderr)
        return 2
    runs, exact = career_phrases(live)
    if len(runs) < MIN_PHRASES:
        print(f"only {len(runs)} career phrases found in the live install; refusing to vouch for the copy",
              file=sys.stderr)
        return 2
    files = public_files()
    out.mkdir(parents=True, exist_ok=True)
    copy_tree(files, out)
    hits = scan(out, files, look_for, runs, exact)
    if hits:
        shutil.rmtree(out)
        print(f"REFUSED: {len(hits)} personal value(s) found; {out} deleted.", file=sys.stderr)
        for name, line, kind in sorted(set(hits)):
            print(f"  {name}:{line}  {kind}", file=sys.stderr)
        return 1
    print(f"{len(files)} files copied to {out}; checked against {len(look_for)} private values, "
          f"{len(runs)} career phrases and {len(exact)} area names and salary figures; nothing found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
