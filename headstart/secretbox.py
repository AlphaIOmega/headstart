"""Secrets in config.yaml, encrypted at rest.

On Windows, the values at SECRET_PATHS are written as "dpapi:v1:<base64>". Only the same Windows account
on the same computer can decrypt them. In the Mac app (HEADSTART_APP=mac) they are written as
"kc:v1:<base64>", sealed with a settings key the app keeps in the login Keychain (desktop/macsecrets.py).
Either way a copy of the settings file (a backup, a zip sent to someone "to look at the logs") does not
carry a usable API key or password. A value that cannot be decrypted reads as blank, and Setup asks for it
again; a save made meanwhile keeps the stored value as it was (keep_unreadable).

Source installs on macOS and Linux are unchanged: values stay plain in a file only its owner can read (0600).

This is protection at rest. A program already running as the same person can ask DPAPI or the Keychain to
decrypt; that is outside what any per-user app can defend against.
"""
from __future__ import annotations

import base64
import copy
import logging
import os
import sys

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


MAC_PREFIX = "kc:v1:"
PREFIXES = (PREFIX, MAC_PREFIX)


class SecretsUnavailable(ValueError):
    """A new or changed secret would have to be written in plain text (the Mac app's Keychain key is not
    in this process). Nothing was written."""


def _on_windows() -> bool:
    return os.name == "nt"


def _mac_app() -> bool:
    return sys.platform == "darwin" and os.environ.get("HEADSTART_APP") == "mac"


def available() -> bool:
    """Encrypt when writing? On Windows and in the Mac app. HEADSTART_PLAIN_SECRETS=1 turns it off on
    Windows (for a person who keeps their settings in a password manager and wants a readable file). The Mac
    app ignores it: its settings key never leaves the Keychain and the engine, so there is nothing to gain."""
    if _mac_app():
        return True
    return _on_windows() and os.environ.get("HEADSTART_PLAIN_SECRETS") != "1"


def sealed(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIXES)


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
    if value.startswith(MAC_PREFIX):
        from .desktop import macsecrets
        try:
            return macsecrets.unseal(value)
        except macsecrets.Unavailable:
            raise ValueError("sealed with the Mac app's Keychain key, which this program does not have") from None
        except ValueError as e:
            raise ValueError(f"cannot be decrypted with this Mac's Headstart key ({e})") from None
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


def _seal_value(value: str) -> str:
    if _mac_app():
        from .desktop import macsecrets
        return macsecrets.seal(value)
    return protect(value)


def seal(data: dict, previous: dict | None = None) -> dict:
    """A copy of `data` with plain secrets encrypted, ready to write to config.yaml.

    In the Mac app without its Keychain key (the command-line tool run from Terminal, or a refused Keychain),
    a plain secret that `previous` (the file as read) already held plainly is left as it was, and any other
    plain secret raises SecretsUnavailable: a new secret is never written in plain text."""
    out = copy.deepcopy(data or {})
    if not available():
        return out
    no_key = False
    if _mac_app():
        from .desktop import macsecrets
        no_key = not macsecrets.has_key()
    for path in SECRET_PATHS:
        parent, key = _get(out, path)
        if parent is None or key not in parent:
            continue
        v = parent[key]
        if isinstance(v, str) and v and not sealed(v):
            if no_key:
                before_parent, before_key = _get(previous or {}, path)
                if before_parent is not None and before_parent.get(before_key) == v:
                    continue
                raise SecretsUnavailable(
                    f"{'.'.join(path)} cannot be saved here: the Headstart app's Keychain key is not available. "
                    "Change it in the Headstart app instead.")
            parent[key] = _seal_value(v)
    return out


def keep_unreadable(out: dict, previous: dict, changes: dict) -> dict:
    """After a save: every secret that was stored encrypted, could not be decrypted here, and was not part
    of `changes` goes back into `out` exactly as it was stored. Without this, saving any other setting while
    the key is missing (Keychain locked, settings copied from another account) would erase the secret."""
    for path in SECRET_PATHS:
        p_parent, p_key = _get(previous or {}, path)
        if p_parent is None or not sealed(p_parent.get(p_key)):
            continue
        try:
            unprotect(p_parent[p_key])
            continue                                  # readable: the merged value is the truth
        except ValueError:
            pass
        c_parent, c_key = _get(changes or {}, path)
        if c_parent is not None and c_key in c_parent:
            continue                                  # the person set this secret just now
        o_parent, o_key = _get(out, path)
        if o_parent is None:
            node = out
            for k in path[:-1]:
                node = node.setdefault(k, {})
            o_parent, o_key = node, path[-1]
        o_parent[o_key] = p_parent[p_key]
    return out


# Secrets that could not be decrypted at the last read, by dotted path, so the dashboard can say which to re-enter.
UNREADABLE: set[str] = set()
WHERE = {"ai.api_key": ("your AI key", "/setup/ai"), "dashboard.password": ("the dashboard password", "/setup/phone"),
         "dashboard.totp_secret": ("the two-step sign-in code", "/system"),
         "notify.ntfy.token": ("the phone push token", "/setup/phone"),
         "notify.ntfy.topic": ("the phone push topic", "/setup/phone"),
         "radar.imap.password": ("the mailbox password", "/setup/extras"),
         "equity.alphavantage_key": ("the market-data key", "/setup/extras")}


def unseal(data: dict) -> dict:
    """A copy of `data` (as read from config.yaml) with every encrypted secret decrypted. One that cannot
    be decrypted becomes "" and is logged by name, never by value."""
    out = copy.deepcopy(data or {})
    for path in SECRET_PATHS:
        parent, key = _get(out, path)
        if parent is None or key not in parent:
            continue
        v = parent[key]
        name = ".".join(path)
        if sealed(v):
            try:
                parent[key] = unprotect(v)
                UNREADABLE.discard(name)
            except ValueError as e:
                log.warning("settings: %s %s; it reads as blank until it is entered again", name, e)
                parent[key] = ""
                UNREADABLE.add(name)
        else:
            UNREADABLE.discard(name)
    return out
