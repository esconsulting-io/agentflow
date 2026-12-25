"""The platform master key has one reader and one format (rulebook CFG-3)."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.config.master_key import master_key_bytes, parse_master_key
from agentflow_core.config.settings import Settings

_KEY = "ab" * 32


def test_master_key_bytes_reads_the_variable_at_call_time(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", _KEY)
    assert master_key_bytes() == bytes.fromhex(_KEY)
    monkeypatch.setenv("ENCRYPTION_KEY", "cd" * 32)
    assert master_key_bytes() == bytes.fromhex("cd" * 32)


@pytest.mark.parametrize("value", [None, ""])
def test_master_key_bytes_refuses_an_unset_key(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    else:
        monkeypatch.setenv("ENCRYPTION_KEY", value)
    with pytest.raises(ValueError, match="ENCRYPTION_KEY environment variable not set"):
        master_key_bytes()


@pytest.mark.parametrize(
    ("raw", "message"),
    [("zz" * 32, "must be a valid hex string"), ("ab" * 16, "must be 32 bytes")],
)
def test_parse_master_key_rejects_malformed_keys(raw, message):
    with pytest.raises(ValueError, match=message):
        parse_master_key(raw)


def test_settings_validates_the_key_at_startup_when_set(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", _KEY)
    key = Settings().ENCRYPTION_KEY
    assert key is not None and key.get_secret_value() == _KEY
    monkeypatch.setenv("ENCRYPTION_KEY", "")
    assert Settings().ENCRYPTION_KEY is None
    monkeypatch.setenv("ENCRYPTION_KEY", "not-hex")
    with pytest.raises(ValidationError, match="ENCRYPTION_KEY must be a valid hex string"):
        Settings()
