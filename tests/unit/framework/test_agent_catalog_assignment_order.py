from unittest.mock import AsyncMock

import pytest

from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("kb_ids", [[], ["00000000-0000-0000-0000-000000000001"]])
async def test_exact_tool_snapshot_leaves_kb_capability_ownership_to_convergence(
    monkeypatch: pytest.MonkeyPatch,
    kb_ids: list[str],
) -> None:
    sync = AsyncMock()
    monkeypatch.setattr("framework.knowledge.kb_capabilities.sync_knowledge_base_capability_assignments", sync)
    catalog = _AgentCatalogMixin()
    replace_resources = AsyncMock()
    replace_tools = AsyncMock()
    monkeypatch.setattr(catalog, "_replace_agent_resource_assignments_in_session", replace_resources)
    monkeypatch.setattr(catalog, "_replace_agent_tool_assignments_in_session", replace_tools)

    await catalog.replace_agent_assignments_in_session(
        AsyncMock(),
        "agent-id",
        tool_ids=["00000000-0000-0000-0000-000000000002"],
        kb_ids=kb_ids,
    )

    assert replace_tools.await_args.kwargs["skipped_unselected_tool_names"] == KB_CAPABILITY_TOOL_NAMES
    sync.assert_awaited_once()


@pytest.mark.asyncio
async def test_artifact_snapshot_preserves_assignment_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = _AgentCatalogMixin()
    replace_artifacts = AsyncMock()
    monkeypatch.setattr(
        catalog,
        "_replace_agent_artifact_assignments_in_session",
        replace_artifacts,
    )

    await catalog.replace_agent_assignments_in_session(
        AsyncMock(),
        "agent-id",
        artifact_ids=["00000000-0000-0000-0000-000000000003"],
        artifact_assignment_source=SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
    )

    assert replace_artifacts.await_args.kwargs["assignment_source"] == SYSTEM_DEFAULT_ASSIGNMENT_SOURCE
