"""Secrets in config.yaml on the Mac app, sealed with a key the Headstart app keeps in the login Keychain.

The Swift app creates a random 256-bit "settings key" as a Keychain item that only Headstart may read
without asking, and hands it to the engine as the first line on the engine's stdin pipe (control.py), never
on the command line or in the environment. The engine then writes each secret as

    kc:v1:<base64( iv[16] | AES-256-CBC(PKCS7) ciphertext | HMAC-SHA-256 tag[32] )>

with separate encryption and MAC keys derived from the settings key by HKDF-SHA-256. The tag covers the
version prefix, the IV and the ciphertext, and is checked in constant time before anything is decrypted.
This is the encrypt-then-MAC construction Fernet uses; AES comes from CommonCrypto, which ships with macOS,
so the engine needs no extra package.

A copied config.yaml, a Time Machine backup or a zip of the settings carries no usable secret. Like the
Windows DPAPI scheme in secretbox.py, this protects data at rest: a program already running as the same
person can ask the Keychain too (macOS asks them first, because it is not Headstart).
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import os
import sys
import threading

PREFIX = "kc:v1:"
KEY_BYTES = 32
_IV, _TAG = 16, 32

_lock = threading.Lock()
_keys: tuple[bytes, bytes] | None = None          # (encryption key, MAC key), derived from the settings key


class Unavailable(ValueError):
    """No settings key in this process (not started by the Mac app, or the Keychain refused)."""


def _hkdf(key: bytes, info: bytes, length: int = 32) -> bytes:
    """HKDF-SHA-256 (RFC 5869) with an all-zero salt."""
    prk = hmac.new(b"\x00" * 32, key, hashlib.sha256).digest()
    out, block, i = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out += block
        i += 1
    return out[:length]


def set_key(key: bytes | None) -> None:
    """Install the settings key for this process (or forget it with None). Raises ValueError for a key that
    is not exactly 32 bytes."""
    global _keys
    if key is None:
        with _lock:
            _keys = None
        return
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise ValueError("the settings key must be 32 bytes")
    key = bytes(key)
    with _lock:
        _keys = (_hkdf(key, b"headstart kc:v1 encryption"), _hkdf(key, b"headstart kc:v1 authentication"))


def has_key() -> bool:
    with _lock:
        return _keys is not None


def _current() -> tuple[bytes, bytes]:
    with _lock:
        if _keys is None:
            raise Unavailable("the Keychain settings key is not available in this process")
        return _keys


# ---- AES-256-CBC through CommonCrypto ---------------------------------------------------------------

_cc = None


def _commoncrypto():
    global _cc
    if _cc is None:
        if sys.platform != "darwin":
            raise Unavailable("CommonCrypto exists only on macOS")
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        fn = lib.CCCrypt
        fn.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
                       ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
                       ctypes.POINTER(ctypes.c_size_t)]
        fn.restype = ctypes.c_int32
        _cc = fn
    return _cc


_ENCRYPT, _DECRYPT, _AES, _PKCS7 = 0, 1, 0, 1


def _aes_cbc(op: int, key: bytes, iv: bytes, data: bytes) -> bytes:
    fn = _commoncrypto()
    out = ctypes.create_string_buffer(len(data) + 16)
    moved = ctypes.c_size_t(0)
    status = fn(op, _AES, _PKCS7, key, len(key), iv, data, len(data), out, len(out), ctypes.byref(moved))
    if status != 0:
        raise ValueError(f"CommonCrypto error {status}")
    return out.raw[:moved.value]


# ---- sealing ------------------------------------------------------------------------------------------

def seal(value: str) -> str:
    enc, mac = _current()
    iv = os.urandom(_IV)
    ct = _aes_cbc(_ENCRYPT, enc, iv, value.encode("utf-8"))
    tag = hmac.new(mac, PREFIX.encode() + iv + ct, hashlib.sha256).digest()
    return PREFIX + base64.b64encode(iv + ct + tag).decode("ascii")


def unseal(value: str) -> str:
    """The plain text of a kc:v1 value. Raises Unavailable without a key, ValueError when the value was not
    sealed with this key or has been changed."""
    if not value.startswith(PREFIX):
        return value
    enc, mac = _current()
    try:
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
    except Exception:
        raise ValueError("not valid base64") from None
    if len(raw) < _IV + 16 + _TAG or (len(raw) - _IV - _TAG) % 16:
        raise ValueError("wrong length")
    iv, ct, tag = raw[:_IV], raw[_IV:-_TAG], raw[-_TAG:]
    want = hmac.new(mac, PREFIX.encode() + iv + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, want):
        raise ValueError("sealed with a different key, or changed")
    try:
        return _aes_cbc(_DECRYPT, enc, iv, ct).decode("utf-8")
    except Exception:
        raise ValueError("does not decrypt") from None


def load_from_keychain(service: str = "Headstart settings key", account: str = "v1") -> bool:
    """For the command-line tool run from Terminal (`headstart-engine doctor`): read the settings key with
    the `security` tool. macOS asks the person first, because `security` is not Headstart. True if a key
    was installed. Never creates a key: only the app does that."""
    import subprocess
    try:
        r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-a", account, "-w"],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    try:
        set_key(decode_key(r.stdout.strip()))
        return True
    except ValueError:
        return False


def decode_key(text: str) -> bytes:
    """The settings key as the app stores and sends it: 64 lowercase hex characters."""
    t = (text or "").strip()
    if len(t) != KEY_BYTES * 2 or any(c not in "0123456789abcdef" for c in t):
        raise ValueError("the settings key is not 64 hex characters")
    return bytes.fromhex(t)
