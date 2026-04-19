"""Tests for the agent manifest endpoint prompt-block surface.

Skills + artifacts assignments are now junction-table-only; the manifest's
``artifacts(db, agent_id)`` and ``skills(db, agent_id)`` helpers require a
real DB and are exercised by component tests instead.
"""

from __future__ import annotations

import pytest

from app.endpoints.manifests import prompts
import framework.prompts  # noqa: F401 — triggers content discovery

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_prompts_for_main_agent_includes_core_blocks() -> None:
    result = prompts("MainAgent")
    static_names = [b["name"] for b in result["static"]]
    assert "soul" in static_names
    assert "role" in static_names
    assert "ui_core" in static_names
    orders = [b["order"] for b in result["static"] if b["order"] is not None]
    assert orders == sorted(orders)


def test_prompts_for_unknown_agent_returns_globals_only() -> None:
    """Agents not targeted by any name-specific block get only ``agent=[]`` globals."""
    result = prompts("NotARealAgent")
    names = [b["name"] for b in result["static"]]
    assert "role" in names
    assert "communication" in names
    assert "tool_guidance" in names
    assert "soul" not in names
    assert "constitution" not in names


def test_prompts_dynamic_blocks_surfaced_for_main_agent() -> None:
    result = prompts("MainAgent")
    names = [b["name"] for b in result["dynamic"]]
    assert "crm_context" in names
    assert "available_knowledge_bases" in names
    assert "tasks_overview" in names
