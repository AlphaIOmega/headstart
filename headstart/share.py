"""Build a copy of Headstart to give to someone else: the program, and nothing of yours.

`headstart share` writes dist/headstart-share-<date>.zip from an allow-list (the package, the
install scripts, the guide). Your settings, career bank, answers, database, packets, logs and
backups are never candidates: they are not on the list. The archive is then scanned for your name,
contact details, employers and every secret in your settings; if anything is found the archive is
deleted and the command fails, naming the file and line but never printing the value.

The tests are left out: they are written around one example search and are for whoever maintains
the code, not for the person receiving it.
"""
from __future__ import annotations

import re
import zipfile
from datetime import datetime
from pathlib import Path

from .config import Config, load_answers, load_profile, load_yaml

TOP = "headstart"                      # the folder the archive unpacks to
INCLUDE_FILES = ("pyproject.toml", "setup.sh", "setup.ps1", "README.md", ".gitignore")
PACKAGE_SUFFIXES = (".py", ".html", ".css", ".js", ".yaml", ".md", ".txt", ".svg", ".png", ".ico", ".json")
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".venv", "data", "config", "dist", "tests", "docs", "launchd"}
PLACEHOLDER = """This folder holds your settings once you have run setup:

  config.yaml     settings and secrets (your AI key, dashboard password, push topic)
  profile.yaml    your career bank: the only facts drafts are written from
  answers.yaml    your standard answers for application forms
  companies.yaml  the companies whose job boards are watched
  guidance.md     standing notes for scoring and drafting

They are written by the browser setup and stay on this computer.
"""


class Leak(Exception):
    """The archive held something personal. `hits` is [(file, line number, what kind)]."""

    def __init__(self, hits: list[tuple[str, int, str]]):
        self.hits = hits
        super().__init__(f"{len(hits)} personal value(s) found")


def files(root: Path) -> list[Path]:
    """Every file that goes into the archive, relative to the project folder."""
    out = [Path(f) for f in INCLUDE_FILES if (root / f).is_file()]
    pkg = root / "headstart"
    for p in sorted(pkg.rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and p.suffix.lower() in PACKAGE_SUFFIXES and not (set(rel.parts) & SKIP_DIRS):
            out.append(rel)
    return out


def _walk(value, out: list[str]) -> None:
    if isinstance(value, dict):
        for v in value.values():
            _walk(v, out)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _walk(v, out)
    elif isinstance(value, str) and value.strip():
        out.append(value.strip())


SECRET_KEYS = ("password", "token", "topic", "api_key", "secret", "totp", "key", "user", "sec_contact", "healthcheck_url")


def needles(cfg: Config) -> list[tuple[str, str, bool]]:
    """(text to look for, what kind of thing it is, whole-word-and-case-sensitive?) from the live install."""
    out: list[tuple[str, str, bool]] = []
    profile = load_profile(cfg)
    ident = profile.get("identity") or {}
    name = str(ident.get("name") or "")
    if name:
        out.append((name, "your name", False))
        for part in name.split():
            if len(part) >= 4:
                out.append((part, "part of your name", True))
    for key in ("email", "phone", "linkedin", "github", "website"):
        v = str(ident.get(key) or "").strip()
        if not v:
            continue
        out.append((v, f"your {key}", False))
        if key == "phone":
            digits = re.sub(r"\D", "", v)
            if len(digits) >= 7:
                out.append((digits[-7:], "your phone number", False))
        if key in ("linkedin", "github"):
            handle = v.rstrip("/").rsplit("/", 1)[-1]
            if len(handle) >= 5:
                out.append((handle, f"your {key} handle", False))
        if key == "email" and "@" in v and len(v.split("@")[0]) >= 5:
            out.append((v.split("@")[0], "your email name", False))
    city = str(ident.get("location") or "").split(",")[0].strip()
    if len(city) >= 5:
        out.append((city, "your city", True))
    for e in profile.get("experiences") or []:
        emp = str(e.get("employer") or "").strip()
        if len(emp) >= 6:
            out.append((emp, "an employer of yours", False))
    for ed in profile.get("education") or []:
        inst = str(ed.get("institution") or "").strip()
        if len(inst) >= 8:
            out.append((inst, "a school of yours", False))
    for v in (load_answers(cfg) or {}).values():
        v = str(v or "").strip()
        if len(v) >= 12:
            out.append((v, "one of your form answers", False))
    from .secretbox import unseal
    raw = unseal(load_yaml(cfg.config_file, {}) or {})     # look for the plain secrets, not their encrypted form

    def secrets_in(node, path=""):
        if isinstance(node, dict):
            for k, v in node.items():
                secrets_in(v, f"{path}.{k}" if path else str(k))
        elif isinstance(node, str) and len(node.strip()) >= 6:
            leaf = path.rsplit(".", 1)[-1].lower()
            if any(s in leaf for s in SECRET_KEYS) and not node.startswith(("http://localhost", "https://ntfy.sh")):
                out.append((node.strip(), f"a secret from your settings ({path})", False))
    secrets_in(raw)
    home = Path.home().name
    if len(home) >= 4:
        out.append((f"/Users/{home}", "your home folder", False))
        out.append((f"/home/{home}", "your home folder", False))
        out.append((f"\\Users\\{home}", "your home folder", False))
    seen, uniq = set(), []
    for text, kind, strict in out:
        if (text.lower(), strict) not in seen:
            seen.add((text.lower(), strict))
            uniq.append((text, kind, strict))
    return uniq


def scan_text(name: str, text: str, look_for: list[tuple[str, str, bool]]) -> list[tuple[str, int, str]]:
    hits = []
    low_lines = None
    lines = text.splitlines()
    for needle, kind, strict in look_for:
        if strict:
            pat = re.compile(r"(?<![A-Za-z])" + re.escape(needle) + r"(?![a-z])")
            for i, line in enumerate(lines, 1):
                if pat.search(line):
                    hits.append((name, i, kind))
                    break
        else:
            if needle.lower() not in text.lower():
                continue
            low_lines = low_lines or [line.lower() for line in lines]
            i = next((n for n, line in enumerate(low_lines, 1) if needle.lower() in line), 1)
            hits.append((name, i, kind))
    return hits


def scan(archive: Path, look_for: list[tuple[str, str, bool]]) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            if Path(info.filename).suffix.lower() in (".png", ".ico"):
                continue
            text = z.read(info).decode("utf-8", errors="replace")
            hits += scan_text(info.filename, text, look_for)
    return hits


def build(cfg: Config, out: Path | None = None, check: bool = True) -> dict:
    """Write the archive and scan it. → {"path", "files", "bytes", "checked"}.
    Raises Leak (after deleting the archive) if anything personal is inside."""
    root = cfg.root
    dest = out or (root / "dist" / f"headstart-share-{datetime.now():%Y%m%d}.zip")
    dest.parent.mkdir(parents=True, exist_ok=True)
    listing = files(root)
    missing = [f for f in ("README.md", "setup.sh", "setup.ps1", "pyproject.toml") if not (root / f).is_file()]
    if missing:
        raise FileNotFoundError("cannot build the share archive: missing " + ", ".join(missing))
    tmp = dest.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in listing:
            info = zipfile.ZipInfo.from_file(root / rel, f"{TOP}/{rel.as_posix()}")
            info.compress_type = zipfile.ZIP_DEFLATED
            if rel.name == "setup.sh":
                info.external_attr = (0o755 & 0xFFFF) << 16          # keep it runnable after unzip
            z.writestr(info, (root / rel).read_bytes())
        z.writestr(f"{TOP}/config/README.txt", PLACEHOLDER)
    look_for = needles(cfg) if check else []
    hits = scan(tmp, look_for) if check else []
    if hits:
        tmp.unlink(missing_ok=True)
        raise Leak(hits)
    tmp.replace(dest)
    return {"path": dest, "files": len(listing) + 1, "bytes": dest.stat().st_size, "checked": len(look_for)}
