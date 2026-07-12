"""Tests for ``tools.internal.load_artifact_spec`` agent scoping.

The ``available_artifacts`` catalog block shows only each type's name +
Level-1 summary bound to the calling agent via ``agent_artifacts``. The
Level-2 ``load_artifact_spec`` tool serves the full teaching body on demand
and must intersect the requested type against the agent's bound catalog so a
hallucinating or adversarial LLM can't read artifact contracts outside its
own catalog by guessing type names.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.artifacts import Artifact
from framework.context.tool_context import clear_context, set_artifacts
from framework.exceptions import ToolError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.internal import load_artifact_spec as load_artifact_spec_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _bind_agent_context():
    set_full_context_fixture(
        bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"), agent_id="agent-main"
    )
    yield
    clear_context()


def _artifact(*, name: str, body: str = "teaching body", label: str = "Label") -> Artifact:
    return Artifact(
        id=f"id-{name}",
        name=name,
        description=f"{name} summary",
        label=label,
        icon="sparkles",
        body=body,
        default_status="Draft",
        in_progress_status="",
    )


async def test_returns_body_for_bound_type():
    async def _list_artifacts(*, db, agent_id, scope=None):
        assert agent_id == "agent-main"
        return [_artifact(name="report", body="**Report:** full contract")]

    with (
        patch.object(load_artifact_spec_module, "list_artifacts", side_effect=_list_artifacts),
        patch.object(load_artifact_spec_module, "get_database", new=AsyncMock(return_value=object())),
    ):
        result = await load_artifact_spec_module.load_artifact_spec("report")

    assert result == "**Report:** full contract"


async def test_rejects_type_outside_agent_catalog():
    """A type that exists in the tenant but isn't bound to the calling agent
    must surface as 'not found' — no tenant-wide fallback."""

    async def _list_artifacts(*, db, agent_id, scope=None):
        return [_artifact(name="report")]

    with (
        patch.object(load_artifact_spec_module, "list_artifacts", side_effect=_list_artifacts),
        patch.object(load_artifact_spec_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_artifact_spec_module.load_artifact_spec("draft_email")

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"
    assert "not found in this agent's catalog" in str(exc_info.value)


@pytest.mark.parametrize("artifact_type", sorted(load_artifact_spec_module.NON_LLM_AUTHORED_ARTIFACT_TYPES))
async def test_rejects_non_llm_authored_type_before_catalog_lookup(artifact_type: str):
    with (
        patch.object(
            load_artifact_spec_module,
            "list_artifacts",
            side_effect=AssertionError("non-authored artifacts must not reach catalog lookup"),
        ),
        patch.object(load_artifact_spec_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_artifact_spec_module.load_artifact_spec(artifact_type)

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"
    assert "not found in this agent's authored artifact catalog" in str(exc_info.value)


async def test_respects_empty_run_scope():
    async def _list_artifacts(*, db, agent_id, scope=None):
        assert scope == []
        return []

    set_artifacts([])
    with (
        patch.object(load_artifact_spec_module, "list_artifacts", side_effect=_list_artifacts),
        patch.object(load_artifact_spec_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_artifact_spec_module.load_artifact_spec("report")

    assert "not found in this agent's catalog" in str(exc_info.value)


async def test_empty_custom_body_returns_neutral_message():
    async def _list_artifacts(*, db, agent_id, scope=None):
        return [_artifact(name="custom_blank", body="", label="Custom Blank")]

    with (
        patch.object(load_artifact_spec_module, "list_artifacts", side_effect=_list_artifacts),
        patch.object(load_artifact_spec_module, "get_database", new=AsyncMock(return_value=object())),
    ):
        result = await load_artifact_spec_module.load_artifact_spec("custom_blank")

    assert "no separately-loadable spec" in result
    assert "Custom Blank" in result


async def test_refuses_when_no_agent_in_context():
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))  # no agent_id

    with pytest.raises(ToolError) as exc_info:
        await load_artifact_spec_module.load_artifact_spec("report")

    assert exc_info.value.error_type == "ARTIFACT_SPEC_LOAD_ERROR"
    assert "agent execution context" in str(exc_info.value)


async def test_rejects_padded_type_before_catalog_lookup():
    async def _list_artifacts(*, db, agent_id, scope=None):
        raise AssertionError("catalog should not load for invalid input")

    with (
        patch.object(load_artifact_spec_module, "list_artifacts", side_effect=_list_artifacts),
        patch.object(load_artifact_spec_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError, match="artifact_type must be"),
    ):
        await load_artifact_spec_module.load_artifact_spec(" report ")
