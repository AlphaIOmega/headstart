"""Who can reach the dashboard, and from which devices someone is signed in (C2).

Sessions live in kv as session:<sha256 of the cookie token>; the token itself is only ever in the browser's
cookie. A session records when it started and was last used, a short device description and whether it began
on this computer, so the list on System → Access and data can say "iPhone, Safari, on another device" and sign
any one of them out.
"""
from __future__ import annotations

import re

from . import db, security
from .config import Config

AGENTS = (("iPhone", r"iPhone"), ("iPad", r"iPad"), ("Android phone", r"Android"), ("Mac", r"Macintosh|Mac OS X"),
          ("Windows PC", r"Windows"), ("Linux computer", r"Linux"))
BROWSERS = (("Edge", r"Edg/"), ("Chrome", r"Chrome/|CriOS/"), ("Firefox", r"Firefox/|FxiOS/"), ("Safari", r"Safari/"))


def describe_agent(ua: str | None) -> str:
    ua = ua or ""
    device = next((name for name, pat in AGENTS if re.search(pat, ua)), "Unknown device")
    browser = next((name for name, pat in BROWSERS if re.search(pat, ua)), "")
    return f"{device}, {browser}" if browser else device


def session_meta(ua: str | None, client: str | None) -> dict:
    """What a new session records besides its times. No address is stored beyond whether it was this computer."""
    return {"device": describe_agent(ua), "local": security.is_loopback(client)}


def sessions(current: str | None = None) -> list[dict]:
    """Signed-in browsers, newest use first. `current` is the hash of the browser asking."""
    out = []
    for r in db.q("SELECT k, v FROM kv WHERE k LIKE 'session:%'"):
        s = db.kv_get(r["k"]) or {}
        h = r["k"].split(":", 1)[1]
        out.append({"id": h, "device": s.get("device") or "A browser signed in before 0.5",
                    "local": s.get("local"), "created": s.get("created"), "seen": s.get("seen") or s.get("created"),
                    "expires": s.get("expires"), "current": h == current})
    return sorted(out, key=lambda s: s["seen"] or "", reverse=True)


def revoke(session_id: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{64}", session_id or ""):
        return False
    return db.changed("DELETE FROM kv WHERE k=?", (f"session:{session_id}",)) > 0


def revoke_others(current: str | None) -> int:
    return db.changed("DELETE FROM kv WHERE k LIKE 'session:%' AND k<>?", (f"session:{current or ''}",))


def remote_status(cfg: Config) -> dict:
    d = cfg["dashboard"]
    plan = security.bind_plan(d)
    asked = security.remote_mode(d)
    return {"mode": plan["mode"], "asked": asked, "refused": plan["refused"], "host": plan["host"],
            "https": bool(d.get("ssl_certfile")), "totp": bool(d.get("totp_secret")),
            "public_url": d.get("public_url") or "",
            "label": {"": "Off: only this computer can open the dashboard",
                      "tailscale": "On, over Tailscale: only your own devices on your private network",
                      "lan": "On, over your home network"}[plan["mode"]]}


def turn_off_remote(cfg: Config) -> None:
    """Back to this computer only. The gate stops answering other devices at once; other devices' sessions end;
    the dashboard listens on 127.0.0.1 from its next start."""
    from . import onboarding
    port = cfg["dashboard"].get("port", 8765)
    onboarding.save_settings(cfg, {"dashboard": {"host": "127.0.0.1", "remote": "",
                                                 "public_url": f"http://localhost:{port}"}})
    for s in sessions():
        if not s["local"]:
            revoke(s["id"])
    db.event(None, "remote_off", "remote access turned off")


def imported_text() -> dict:
    """What raw text from imports is kept (resumes, letters, a LinkedIn export) until it is removed."""
    from . import onboarding
    src = onboarding.sources()
    li = onboarding.linkedin_export()
    return {"files": [{"name": s["name"], "kind": s["kind"], "chars": s.get("chars") or len(s.get("text") or ""),
                       "added": s.get("added")} for s in src],
            "linkedin": bool(li), "chars": sum(s.get("chars") or len(s.get("text") or "") for s in src)}


def clear_imported_text() -> int:
    """Remove the raw imported text. The career bank (config/profile.yaml) and saved answers are untouched;
    so is a draft bank you have not saved yet, which holds only what you would confirm."""
    from . import onboarding
    n = len(onboarding.sources()) + (1 if onboarding.linkedin_export() else 0)
    onboarding.clear_sources()
    db.kv_del("setup:notes")
    db.event(None, "imports_cleared", f"{n} imported source{'s' if n != 1 else ''} removed")
    return n
