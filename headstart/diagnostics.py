"""A support bundle that is safe to send someone (C2).

redact() removes, from any text: every configured secret (API key, dashboard password and two-step secret, phone
topic and token, mailbox password, market-data key, whether stored plain or sealed), the person's name, email,
phone, LinkedIn and street location from the career bank, any email address or phone number, common API-key and
bearer-token shapes, secrets in URL query strings, and the home folder's user name. What is left is what helps
diagnose: versions, settings shape, queue and delivery health, counts and log lines with values replaced by
[name], [email], [secret] and so on.

bundle() builds a .zip in memory: about.json (versions, platform, health, counts; no content), settings.yaml
(config with every secret blanked, then redacted), log.txt (the last 2,000 lines of headstart.log, redacted).
No database, career bank text, packet, answer, job description or email body is included.
"""
from __future__ import annotations

import io
import json
import os
import platform
import re
import zipfile
from pathlib import Path

import yaml

from . import db
from .config import Config, load_profile, load_yaml
from .util import now_iso

LOG_LINES = 2000
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<![\w/.-])(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?![\w/-])")
KEYS = re.compile(r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|"
                  r"xox[abpr]-[A-Za-z0-9-]{10,}|tk_[A-Za-z0-9]{16,})")
BEARER = re.compile(r"(?i)(bearer|basic|authorization:?)\s+[A-Za-z0-9._~+/=-]{8,}")
QUERY = re.compile(r"(?i)([?&](?:token|key|api_key|apikey|password|pass|secret|auth|code|sig|signature)=)[^&\s\"']+")
SEALED = re.compile(r"\b(?:dpapi|kc):v1:[A-Za-z0-9+/=]+")


def _secrets(cfg: Config) -> list[str]:
    from .secretbox import SECRET_PATHS
    out = []
    for path in SECRET_PATHS:
        node = cfg
        for k in path:
            node = node.get(k) if isinstance(node, dict) else None
        if isinstance(node, str) and len(node.strip()) >= 4:
            out.append(node.strip())
    return out


def _personal(cfg: Config) -> list[tuple[str, str]]:
    try:
        ident = (load_profile(cfg) or {}).get("identity") or {}
    except Exception:
        ident = {}
    out = []
    name = str(ident.get("name") or "").strip()
    if name:
        out.append((name, "[name]"))
        out += [(part, "[name]") for part in name.split() if len(part) >= 3]
    for key, label in (("email", "[email]"), ("phone", "[phone]"), ("linkedin", "[linkedin]"), ("location", "[location]"),
                       ("address", "[address]"), ("website", "[website]"), ("github", "[github]")):
        v = str(ident.get(key) or "").strip()
        if len(v) >= 4:
            out.append((v, label))
    return out


def redact(text: str, cfg: Config) -> str:
    if not text:
        return text
    for s in sorted(_secrets(cfg), key=len, reverse=True):
        text = text.replace(s, "[secret]")
    text = SEALED.sub("[secret]", text)
    text = KEYS.sub("[secret]", text)
    text = BEARER.sub(lambda m: f"{m.group(1)} [secret]", text)
    text = QUERY.sub(lambda m: m.group(1) + "[secret]", text)
    personal = sorted(_personal(cfg), key=lambda p: len(p[0]), reverse=True)
    for value, label in personal:                     # whole values first (an email, a LinkedIn address)
        if label != "[name]":
            text = re.sub(re.escape(value), label, text, flags=re.IGNORECASE)
    text = EMAIL.sub("[email]", text)
    text = PHONE.sub("[phone]", text)
    for value, label in personal:                     # then the name and its parts, as whole words
        if label == "[name]":
            text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", label, text, flags=re.IGNORECASE)
    home = str(Path.home())
    if len(home) > 3:
        text = text.replace(home, "~")
    user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    if len(user) >= 3:
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(user)}(?![A-Za-z0-9])", "[user]", text)
    return text


def _settings(cfg: Config) -> str:
    from .secretbox import SECRET_PATHS
    stored = load_yaml(cfg.config_file, {}) or {}
    for path in SECRET_PATHS:
        node = stored
        for k in path[:-1]:
            node = node.get(k) if isinstance(node, dict) else None
        if isinstance(node, dict) and node.get(path[-1]):
            node[path[-1]] = "[set]"
    return yaml.safe_dump(stored, sort_keys=False, allow_unicode=True)


def about(cfg: Config) -> dict:
    from . import __version__, notify
    counts = {t: db.scalar(f"SELECT COUNT(*) FROM {t}") for t in ("jobs", "packets", "tasks", "events", "outbox")}
    return {"made_at": now_iso(), "version": __version__, "python": platform.python_version(),
            "platform": platform.platform(terse=True), "ai_engine": (cfg.get("ai") or {}).get("engine"),
            "remote_access": __import__("headstart.access", fromlist=["x"]).remote_status(cfg)["mode"] or "off",
            "queue": db.queue_health(), "pushes": notify.outbox_health(), "counts": counts,
            "features": {k: bool(v) for k, v in (cfg.get("features") or {}).items()}}


def bundle(cfg: Config) -> bytes:
    log_path = cfg.data_dir / "headstart.log"
    lines = []
    if log_path.exists():
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-LOG_LINES:]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("about.json", redact(json.dumps(about(cfg), indent=1, default=str), cfg))
        z.writestr("settings.yaml", redact(_settings(cfg), cfg))
        z.writestr("log.txt", redact("".join(lines), cfg))
        z.writestr("README.txt", "Headstart diagnostics. Secrets and personal details were replaced with [secret], "
                                 "[name], [email], [phone] and similar. No career bank, packet, answer, job text or "
                                 "email is included.\n")
    return buf.getvalue()
