"""Tests for the agent manifest endpoint handlers."""

from __future__ import annotations

import pytest

from app.endpoints.manifests import artifacts_for, prompts_for, skills_for
import framework.prompts  # noqa: F401 — triggers content discovery

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_prompts_for_main_agent_includes_core_blocks() -> None:
    result = prompts_for("MainAgent")
    static_names = [b["name"] for b in result["static"]]
    assert "soul" in static_names
    assert "role" in static_names
    assert "ui_core" in static_names
    # Orders present and monotonically non-decreasing.
    orders = [b["order"] for b in result["static"] if b["order"] is not None]
    assert orders == sorted(orders)


def test_prompts_for_unknown_agent_returns_globals_only() -> None:
    """Agents not targeted by any name-specific block get only ``agent=[]`` globals."""
    result = prompts_for("NotARealAgent")
    names = [b["name"] for b in result["static"]]
    # Global blocks (agent=[]): role, communication, tool_guidance, cached_results, error_handling
    assert "role" in names
    assert "communication" in names
    assert "tool_guidance" in names
    # Agent-scoped blocks (soul, constitution, ui_core) should NOT appear.
    assert "soul" not in names
    assert "constitution" not in names


def test_prompts_dynamic_blocks_surfaced_for_main_agent() -> None:
    result = prompts_for("MainAgent")
    names = [b["name"] for b in result["dynamic"]]
    # Framework-shipped session-tier blocks for MainAgent.
    assert "crm_context" in names
    assert "knowledge_bases" in names
    assert "tasks_overview" in names


def test_artifacts_for_main_agent_includes_targeted_drafts() -> None:
    types = [a["type"] for a in artifacts_for("MainAgent")]
    assert "draft_email" in types
    assert "draft_task" in types
    assert "report" in types


def test_artifacts_without_agent_scope_are_global() -> None:
    """Artifacts declared without any ``agent=`` list appear for every agent."""
    types = [a["type"] for a in artifacts_for("NotARealAgent")]
    assert "calendar" in types  # calendar() has no agent scope — global catalog entry
    assert "records_table" in types


def test_skills_for_agent_returns_list() -> None:
    # Skills may be empty in this environment; just assert the shape.
    result = skills_for("MainAgent")
    assert isinstance(result, list)
    for entry in result:
        assert "name" in entry and "description" in entry
