"""Tests for retention-related settings validation."""

from __future__ import annotations

import importlib

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_agent_lab_trace_phase_retention_is_independent_from_snapshot_retention(monkeypatch):
    import config.settings as settings

    monkeypatch.setenv("LLM_REQUEST_SNAPSHOT_RETENTION_DAYS", "14")
    monkeypatch.setenv("AGENT_LAB_TRACE_PHASE_RETENTION_DAYS", "30")
    try:
        importlib.reload(settings)
        assert settings.LLM_REQUEST_SNAPSHOT_RETENTION_DAYS == 14
        assert settings.AGENT_LAB_TRACE_PHASE_RETENTION_DAYS == 30
    finally:
        monkeypatch.setenv("LLM_REQUEST_SNAPSHOT_RETENTION_DAYS", "30")
        monkeypatch.setenv("AGENT_LAB_TRACE_PHASE_RETENTION_DAYS", "21")
        importlib.reload(settings)
