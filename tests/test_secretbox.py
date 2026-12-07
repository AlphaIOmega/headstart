"""Secrets in config.yaml are encrypted with the Windows login (DPAPI). Off Windows the real cipher cannot
run, so most tests swap in a reversible stand-in and check everything around it; the last test runs the
real DPAPI round trip on Windows (the CI build machine)."""
import base64
import os

import pytest
import yaml

from headstart import config as _config
from headstart import onboarding as ob
from headstart import secretbox


@pytest.fixture()
def fake_dpapi(monkeypatch):
    """A stand-in cipher: reversible, obviously not the plain text, and refusing blobs it did not make."""
    def crypt(data: bytes, protect: bool) -> bytes:
        if protect:
            return b"FAKE" + data[::-1]
        if not data.startswith(b"FAKE"):
            raise OSError(13, "not ours")
        return data[4:][::-1]
    monkeypatch.setattr(secretbox, "_crypt", crypt)
    monkeypatch.setattr(secretbox, "_on_windows", lambda: True)
    monkeypatch.delenv("HEADSTART_PLAIN_SECRETS", raising=False)


SETTINGS = {"ai": {"engine": "openai", "api_key": "sk-live-123", "tiers": {"fast": "m"}},
            "dashboard": {"password": "pw-abc", "port": 8765, "totp_secret": ""},
            "notify": {"ntfy": {"topic": "headstart-0123456789abcdef", "token": "tk_9"}}}


def test_seal_encrypts_exactly_the_secret_paths(fake_dpapi):
    sealed = secretbox.seal(SETTINGS)
    assert sealed["ai"]["api_key"].startswith("dpapi:v1:") and "sk-live-123" not in str(sealed)
    assert sealed["dashboard"]["password"].startswith("dpapi:v1:")
    assert sealed["notify"]["ntfy"]["topic"].startswith("dpapi:v1:")
    assert sealed["ai"]["engine"] == "openai" and sealed["dashboard"]["port"] == 8765
    assert sealed["dashboard"]["totp_secret"] == "", "blank stays blank"
    assert SETTINGS["ai"]["api_key"] == "sk-live-123", "the input is not modified"
    assert secretbox.seal(sealed) == sealed, "already encrypted values are not encrypted twice"
    assert secretbox.unseal(sealed) == SETTINGS


def test_a_value_that_cannot_be_decrypted_reads_as_blank(fake_dpapi, caplog):
    other = "dpapi:v1:" + base64.b64encode(b"someone else's blob").decode()
    out = secretbox.unseal({"ai": {"api_key": other}, "dashboard": {"password": "dpapi:v1:%%%not-base64"}})
    assert out["ai"]["api_key"] == "" and out["dashboard"]["password"] == ""
    assert "ai.api_key" in caplog.text and "someone" not in caplog.text


def test_a_value_that_cannot_be_decrypted_reads_as_blank(caplog):
    out = secretbox.unseal({"ai": {"api_key": "dpapi:v1:AAAA"}})
    assert out["ai"]["api_key"] == ""
    # Off Windows nothing can open it; on Windows "AAAA" is not a blob this account sealed.
    assert ("cannot be decrypted by this Windows account" if os.name == "nt" else "Windows login") in caplog.text
    assert "ai.api_key" in caplog.text


def test_nothing_changes_off_windows():
    if os.name == "nt":
        pytest.skip("Windows encrypts")
    assert secretbox.seal(SETTINGS) == SETTINGS


def test_settings_file_holds_only_encrypted_secrets_and_loads_back(fake_dpapi, cfg):
    ob.save_settings(cfg, {"ai": {"api_key": "sk-live-123"}, "dashboard": {"password": "pw-abc"}})
    raw = cfg.config_file.read_text(encoding="utf-8")
    assert "sk-live-123" not in raw and "pw-abc" not in raw and "dpapi:v1:" in raw
    assert cfg["ai"]["api_key"] == "sk-live-123", "the running settings hold the plain value"
    loaded = _config.load_config(path=cfg.config_file, fresh=True)
    assert loaded["ai"]["api_key"] == "sk-live-123" and loaded["dashboard"]["password"] == "pw-abc"
    # A later save of something else keeps the secrets encrypted and intact.
    ob.save_settings(cfg, {"dashboard": {"port": 9000}})
    data = yaml.safe_load(cfg.config_file.read_text(encoding="utf-8"))
    assert data["dashboard"]["port"] == 9000 and data["ai"]["api_key"].startswith("dpapi:v1:")
    assert secretbox.unseal(data)["ai"]["api_key"] == "sk-live-123"


def test_share_scan_looks_for_the_plain_secret(fake_dpapi, cfg):
    from headstart import share
    ob.save_settings(cfg, {"ai": {"api_key": "sk-live-123456789"}})
    assert any(text == "sk-live-123456789" for text, _kind, _w in share.needles(cfg))


@pytest.mark.skipif(os.name != "nt", reason="DPAPI exists only on Windows")
def test_real_dpapi_round_trip():
    s = secretbox.protect("sk-ant-real-looking-ünïcode-✓")
    assert s.startswith("dpapi:v1:") and "real-looking" not in s
    assert secretbox.unprotect(s) == "sk-ant-real-looking-ünïcode-✓"
    with pytest.raises(ValueError):
        secretbox.unprotect("dpapi:v1:" + base64.b64encode(b"x" * 40).decode())
