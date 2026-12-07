"""Secrets in config.yaml, encrypted with the person's Windows login (DPAPI).

On Windows, the values at SECRET_PATHS are written as "dpapi:v1:<base64>". Only the same Windows account
on the same computer can decrypt them, so a copy of the settings file (a backup, a zip sent to someone
"to look at the logs") does not carry a usable API key or password. A value that cannot be decrypted
reads as blank, and Setup asks for it again.

On macOS and Linux nothing changes: values stay plain in a file only its owner can read (0600).

This is protection at rest. A program already running as the same Windows user can ask DPAPI to decrypt,
exactly as Headstart does; that is outside what any per-user app can defend against.
"""
from __future__ import annotations

import base64
import copy
import logging
import os

log = logging.getLogger(__name__)

PREFIX = "dpapi:v1:"
SECRET_PATHS: tuple[tuple[str, ...], ...] = (
    ("ai", "api_key"),
    ("dashboard", "password"),
    ("dashboard", "totp_secret"),
    ("notify", "ntfy", "token"),
    ("notify", "ntfy", "topic"),
    ("radar", "imap", "password"),
    ("equity", "alphavantage_key"),
)
# Mixed into every encryption so another program's DPAPI blobs are never mistaken for ours.
_ENTROPY = b"Headstart settings secret v1"


def _on_windows() -> bool:
    return os.name == "nt"


def available() -> bool:
    """Encrypt when writing? Windows only. HEADSTART_PLAIN_SECRETS=1 turns it off (for a person who keeps
    their settings in a password manager and wants a readable file)."""
    return _on_windows() and os.environ.get("HEADSTART_PLAIN_SECRETS") != "1"


# ---- DPAPI through ctypes (Windows) ----------------------------------------------------------------

def _crypt(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b: bytes):
        buf = ctypes.create_string_buffer(b, len(b))
        return DATA_BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    PBLOB = ctypes.POINTER(DATA_BLOB)
    CRYPTPROTECT_UI_FORBIDDEN = 0x1

    data_in, keep_in = blob(data)
    entropy, keep_ent = blob(_ENTROPY)
    out = DATA_BLOB()
    if protect:
        fn = crypt32.CryptProtectData
        fn.argtypes = [PBLOB, wintypes.LPCWSTR, PBLOB, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, PBLOB]
        fn.restype = wintypes.BOOL
        ok = fn(ctypes.byref(data_in), "Headstart", ctypes.byref(entropy), None, None,
                CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    else:
        fn = crypt32.CryptUnprotectData
        fn.argtypes = [PBLOB, ctypes.c_void_p, PBLOB, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, PBLOB]
        fn.restype = wintypes.BOOL
        ok = fn(ctypes.byref(data_in), None, ctypes.byref(entropy), None, None,
                CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise OSError(ctypes.get_last_error(), "DPAPI call failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))
        del keep_in, keep_ent


def protect(value: str) -> str:
    return PREFIX + base64.b64encode(_crypt(value.encode("utf-8"), True)).decode("ascii")


def unprotect(value: str) -> str:
    """The plain value of an encrypted one. Raises ValueError when it cannot be decrypted here."""
    if not value.startswith(PREFIX):
        return value
    if not _on_windows():
        raise ValueError("encrypted with a Windows login; cannot be read on this system")
    try:
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
        return _crypt(raw, False).decode("utf-8")
    except Exception as e:                          # wrong account or computer, damaged text
        raise ValueError(f"cannot be decrypted by this Windows account ({e})") from None


# ---- whole settings dicts --------------------------------------------------------------------------

def _get(d: dict, path: tuple[str, ...]):
    for k in path[:-1]:
        d = d.get(k) if isinstance(d, dict) else None
        if not isinstance(d, dict):
            return None, None
    return d, path[-1]


def seal(data: dict) -> dict:
    """A copy of `data` with plain secrets encrypted (Windows), ready to write to config.yaml."""
    out = copy.deepcopy(data or {})
    if not available():
        return out
    for path in SECRET_PATHS:
        parent, key = _get(out, path)
        if parent is None or key not in parent:
            continue
        v = parent[key]
        if isinstance(v, str) and v and not v.startswith(PREFIX):
            parent[key] = protect(v)
    return out


def unseal(data: dict) -> dict:
    """A copy of `data` (as read from config.yaml) with every encrypted secret decrypted. One that cannot
    be decrypted becomes "" and is logged by name, never by value."""
    out = copy.deepcopy(data or {})
    for path in SECRET_PATHS:
        parent, key = _get(out, path)
        if parent is None or key not in parent:
            continue
        v = parent[key]
        if isinstance(v, str) and v.startswith(PREFIX):
            try:
                parent[key] = unprotect(v)
            except ValueError as e:
                log.warning("settings: %s %s; it reads as blank until it is entered again", ".".join(path), e)
                parent[key] = ""
    return out
