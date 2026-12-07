"""What of yours must never be published: the values to look for, and a scan for them.

needles() reads the live install for your name and its parts, contact details, city, employers,
schools, long form answers, every secret in your settings and your home-folder path. scan_text()
finds them in a file's text and reports the line and kind, never the value itself.
The publishing script uses both before anything is copied to the public repository.
"""
from __future__ import annotations

import re
from pathlib import Path

from .config import Config, load_answers, load_profile, load_yaml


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
