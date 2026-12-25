"""Numeric environment settings are bounded (rulebook CFG-2, CQ-114)."""

from __future__ import annotations

import pytest

import agentflow_core.config.settings as config_settings


def test_int_env_uses_default_when_unset(monkeypatch):
    monkeypatch.delenv("CFG2_INT", raising=False)
    assert config_settings._int_env("CFG2_INT", 7, ge=1) == 7


@pytest.mark.parametrize(
    ("raw", "message"),
    [("abc", "must be an integer"), ("0", "must be a positive integer"), ("101", "must be at most 100")],
)
def test_int_env_rejects_out_of_bounds_values(monkeypatch, raw, message):
    monkeypatch.setenv("CFG2_INT", raw)
    with pytest.raises(ValueError, match=f"CFG2_INT {message}"):
        config_settings._int_env("CFG2_INT", 7, ge=1, le=100)


@pytest.mark.parametrize(("raw", "expected"), [(None, None), ("0", None), ("12", 12)])
def test_optional_positive_limit_models_off_as_none(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("CFG2_LIMIT", raising=False)
    else:
        monkeypatch.setenv("CFG2_LIMIT", raw)
    assert config_settings._optional_positive_int_env("CFG2_LIMIT") == expected


def test_optional_positive_limit_rejects_negative_values(monkeypatch):
    monkeypatch.setenv("CFG2_LIMIT", "-1")
    with pytest.raises(ValueError, match="CFG2_LIMIT must be at least 0"):
        config_settings._optional_positive_int_env("CFG2_LIMIT")


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("nan", "must be a finite number"),
        ("inf", "must be a finite number"),
        ("0", "must be greater than 0"),
        ("101", "must be at most 100"),
    ],
)
def test_float_env_rejects_non_finite_and_out_of_bounds_values(monkeypatch, raw, message):
    monkeypatch.setenv("CFG2_PCT", raw)
    with pytest.raises(ValueError, match=f"CFG2_PCT {message}"):
        config_settings._float_env("CFG2_PCT", 90.0, gt=0.0, le=100.0)
