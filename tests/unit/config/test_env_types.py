"""The one boolean dialect for environment configuration (rulebook CFG-2)."""

from __future__ import annotations

from pydantic import Field, ValidationError
from pydantic_settings import BaseSettings
import pytest

from agentflow_core.config.env_types import StrictEnvBool, env_bool, parse_bool


class _Flags(BaseSettings):
    ON_BY_DEFAULT: StrictEnvBool = Field(default=True)
    OPTIONAL: StrictEnvBool | None = Field(default=None)


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "On"])
def test_true_words(raw):
    assert parse_bool("X", raw) is True


@pytest.mark.parametrize("raw", ["0", "false", "False", " no ", "OFF"])
def test_false_words(raw):
    assert parse_bool("X", raw) is False


@pytest.mark.parametrize("raw", ["t", "f", "y", "n", "enabled", "2"])
def test_unknown_values_raise_instead_of_turning_false(raw):
    with pytest.raises(ValueError, match="X must be a boolean value"):
        parse_bool("X", raw)


def test_env_bool_uses_default_when_unset_or_blank(monkeypatch):
    monkeypatch.delenv("CFG2_FLAG", raising=False)
    assert env_bool("CFG2_FLAG", default=True) is True
    monkeypatch.setenv("CFG2_FLAG", "  ")
    assert env_bool("CFG2_FLAG", default=False) is False
    monkeypatch.setenv("CFG2_FLAG", "on")
    assert env_bool("CFG2_FLAG", default=False) is True


def test_settings_field_uses_the_same_dialect(monkeypatch):
    monkeypatch.setenv("ON_BY_DEFAULT", "")
    monkeypatch.setenv("OPTIONAL", "")
    assert (_Flags().ON_BY_DEFAULT, _Flags().OPTIONAL) == (True, None)
    monkeypatch.setenv("ON_BY_DEFAULT", "off")
    monkeypatch.setenv("OPTIONAL", "YES")
    assert (_Flags().ON_BY_DEFAULT, _Flags().OPTIONAL) == (False, True)
    monkeypatch.setenv("ON_BY_DEFAULT", "t")
    with pytest.raises(ValidationError, match="ON_BY_DEFAULT must be a boolean value"):
        _Flags()
