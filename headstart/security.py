"""Dashboard security helpers: TOTP (RFC 6238) and the network allow-list."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import secrets
import struct
import re
import time
from urllib.parse import quote


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp(secret: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    counter = int((at if at is not None else time.time()) // step)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def verify(secret: str, code: str, window: int = 1, at: float | None = None) -> bool:
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if not secret or len(code) != 6:
        return False
    now = at if at is not None else time.time()
    return any(hmac.compare_digest(totp(secret, now + i * 30), code) for i in range(-window, window + 1))


def otpauth_uri(secret: str, account: str = "dashboard", issuer: str = "Headstart") -> str:
    return f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}"


def ip_allowed(ip: str | None, networks) -> bool:
    if not networks:
        return True
    if not ip:
        return False
    if ip in ("testclient", "localhost"):
        return True
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    for n in networks:
        try:
            if addr in ipaddress.ip_network(n, strict=False):
                return True
        except ValueError:
            continue
    return False


# ---- requests from web pages that are not the dashboard ------------------------------------------
#
# The dashboard listens on this computer. Any web page the person opens in a browser can try to send
# requests to it: a form that POSTs to http://127.0.0.1:8765/... (cross-site request forgery), or a
# domain that re-resolves to 127.0.0.1 so the attacker's page can read the answers (DNS rebinding).
# host_allowed() refuses every Host name except this computer's own names, IP literals and the host of
# dashboard.public_url (rebinding needs a domain name). origin_allowed() refuses state-changing
# requests sent from another origin, which also covers the gap SameSite=Lax cookies leave: another web
# server on localhost, on any port, counts as the "same site".

LOOPBACK_NAMES = {"localhost", "localhost.", "testclient"}       # "testclient" = Starlette's test client
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def is_loopback(ip: str | None) -> bool:
    if not ip:
        return False
    if ip in LOOPBACK_NAMES:
        return True
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def split_host(value: str | None) -> tuple[str, str]:
    """('host', 'port') from a Host header or URL netloc; host lower-cased, brackets and a trailing dot
    removed. ('', '') when it cannot be read."""
    v = (value or "").strip().lower()
    if not v or any(c in v for c in " /\\@?#"):
        return "", ""
    if v.startswith("["):
        end = v.find("]")
        if end < 0:
            return "", ""
        host, rest = v[1:end], v[end + 1:]
        if rest and not rest.startswith(":"):
            return "", ""
        return host, rest[1:]
    if v.count(":") > 1:                       # a bare IPv6 address is not a valid Host header
        return "", ""
    host, _, port = v.partition(":")
    return host.rstrip("."), port


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        return False


def host_allowed(host_header: str | None, public_url: str = "", extra=()) -> bool:
    host, port = split_host(host_header)
    if not host or (port and not port.isdigit()):
        return False
    if host == "localhost" or _is_ip(host):
        return True
    from urllib.parse import urlsplit
    try:
        own = (urlsplit(public_url or "").hostname or "").lower().rstrip(".")
    except ValueError:
        own = ""
    return host == own or host in {str(h).lower().rstrip(".") for h in extra or ()}


def _netloc(url: str) -> tuple[str, str] | None:
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.netloc:
        return None
    host, port = split_host(u.netloc)
    if not host:
        return None
    return host, port or ("443" if u.scheme == "https" else "80")


def origin_allowed(method: str, origin: str | None, referer: str | None, host_header: str | None,
                   scheme: str = "http") -> bool:
    """False for a state-changing request whose Origin (or, without one, Referer) names another
    host:port than the one it was sent to. Requests with neither header (scripts, curl) pass: browsers
    always send Origin on cross-origin POSTs."""
    if (method or "GET").upper() in SAFE_METHODS:
        return True
    host, port = split_host(host_header)
    if not host:
        return False
    here = (host, port or ("443" if scheme == "https" else "80"))
    if origin is not None and origin.strip():
        if origin.strip().lower() == "null":   # sandboxed frames, file:// pages, some redirects
            return False
        return _netloc(origin.strip()) == here
    if referer:
        return _netloc(referer.strip()) == here
    return True


def local_path(target: str | None) -> bool:
    """True only for a path on this dashboard ("/jobs?x=1"), safe to redirect to after sign-in. Refuses
    "//host" and "/\\host" (browsers read a backslash as a slash), schemes, and control characters."""
    t = target or ""
    if not t.startswith("/") or t.startswith("//") or "\\" in t:
        return False
    return not any(ord(c) < 0x20 or ord(c) == 0x7F for c in t)


# ---- remote access: off by default, and a phone only reads and triages ----------------------------------
#
# The dashboard listens on this computer only (127.0.0.1) unless dashboard.host names a network address.
# Remote access then needs a dashboard password, and its mode says who may connect:
#   "tailscale"  only Tailscale's private addresses (100.64.0.0/10, fd7a:115c:a1e0::/48): the supported way to
#                reach Headstart from a phone, encrypted end to end and limited to your own devices
#   "lan"        the private networks in dashboard.allowed_networks (home Wi-Fi). A settings file from before
#                0.5 that names a network host without a mode is read as "lan", so an intentional bind keeps
#                working; docs/data-map.md describes the migration
# Whatever the mode, a device that is not this computer may read every page and do triage only (skip, record
# an outcome, sort replies and suggestions, snooze a follow-up, sign itself out). Approving, editing, prefill,
# Setup, settings, backups and diagnostics stay on this computer. Turning remote access off works from anywhere
# and takes effect at once: the gate stops answering other devices before the dashboard restarts on 127.0.0.1.

TAILSCALE_NETWORKS = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "")
REMOTE_MODES = ("tailscale", "lan")


def remote_mode(dash: dict) -> str:
    """"" (this computer only), "tailscale" or "lan": what dashboard settings ask for, before the password check."""
    if str(dash.get("host") or "").strip() in LOCAL_HOSTS:
        return ""
    mode = str(dash.get("remote") or "").strip().lower()
    return mode if mode in REMOTE_MODES else "lan"


def bind_plan(dash: dict) -> dict:
    """Where the dashboard listens and why: {"host", "mode", "refused"}. Remote access without a password is
    refused: the dashboard then listens on 127.0.0.1 and `refused` says why."""
    mode = remote_mode(dash)
    if not mode:
        return {"host": "127.0.0.1" if not str(dash.get("host") or "").strip() else str(dash["host"]).strip(),
                "mode": "", "refused": None}
    if not dash.get("password"):
        return {"host": "127.0.0.1", "mode": "", "refused": "remote access needs a dashboard password"}
    return {"host": str(dash["host"]).strip(), "mode": mode, "refused": None}


def remote_allowed(ip: str | None, mode: str, networks) -> bool:
    """May this address reach the dashboard at all?"""
    if is_loopback(ip):
        return True
    if mode == "tailscale":
        return ip_allowed(ip, TAILSCALE_NETWORKS)
    if mode == "lan":
        return ip_allowed(ip, networks)
    return False


# What another device may change. Everything else that changes something is for this computer.
REMOTE_TRIAGE = tuple(re.compile(p) for p in (
    r"/login", r"/logout",
    r"/job/\d+/(skip|outcome|snooze|archive|restore|undo|save)",
    r"/job/\d+/followup/(sent|snooze|stop)",
    r"/replies/\d+/(confirm|dismiss|reassign)",
    r"/suggestions/\d+/(accept|dismiss)",
    r"/careers/(looked|dismiss)",
    r"/settings/ui",
    r"/devices/(this|[0-9a-f]{64})/signout", r"/devices/remote/off",
))


def remote_may(method: str, path: str) -> bool:
    """For a request from another device: reading is fine except Setup and diagnostics; changes only triage."""
    if method.upper() in SAFE_METHODS:
        return not path.startswith(("/setup", "/system/diagnostics"))
    return any(p.fullmatch(path) for p in REMOTE_TRIAGE)
