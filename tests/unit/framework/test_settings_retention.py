"""Tests for retention-related settings validation."""

from __future__ import annotations

import importlib

import pytest


@pytest.mark.protected_behavior("security-0451")
def test_agent_lab_trace_phase_retention_is_independent_from_snapshot_retention(monkeypatch):
    import agentflow_core.config.settings as settings_module

    # ``importlib.reload`` re-executes the module in place, rebinding every
    # attribute — including the ``settings`` Settings instance — to NEW objects.
    # Modules that did ``from agentflow_core.config.settings import settings`` keep the old
    # instance, so leaving a reloaded namespace behind splits the singleton's
    # identity for the rest of the session and silently defeats later
    # ``monkeypatch.setattr(settings, ...)`` calls in unrelated tests. Snapshot
    # the namespace and restore it so every original object identity survives.
    original_namespace = dict(settings_module.__dict__)
    monkeypatch.setenv("LLM_REQUEST_SNAPSHOT_RETENTION_DAYS", "14")
    monkeypatch.setenv("AGENT_LAB_TRACE_PHASE_RETENTION_DAYS", "30")
    try:
        importlib.reload(settings_module)
        assert settings_module.LLM_REQUEST_SNAPSHOT_RETENTION_DAYS == 14
        assert settings_module.AGENT_LAB_TRACE_PHASE_RETENTION_DAYS == 30
    finally:
        settings_module.__dict__.clear()
        settings_module.__dict__.update(original_namespace)
