"""A real saved identity is available only after an authorized artifact creation succeeds."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.artifacts.catalog import Artifact
from agentflow_core.context.tool_context import clear_context, set_runtime_resources
from agentflow_core.database.base import ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.resource_catalog import RuntimeResourceCatalog
from agentflow_core.tools import artifact_action_input as module
from agentflow_core.tools.runtime_context import build_tool_runtime_context


@pytest.fixture
def creation(monkeypatch):
    clear_context()
    content = {"title": "Evidence — Café", "content": "# Evidence\n\nReadiness is **75%**.\n"}
    saved = ArtifactData(
        id="art_new_evidence",
        conversation_id="conv_create",
        artifact_type="report",
        content=content,
        state={"stream_status": "complete"},
        created_by_part_id="part_create",
    )
    db = SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))
    catalog = RuntimeResourceCatalog(
        skills=[],
        artifacts=[
            Artifact(
                id="report-type",
                name="report",
                label="Report",
                description="Report",
                body="",
                icon="description",
                default_status="Ready",
                in_progress_status="Writing",
            )
        ],
    )
    persist = AsyncMock(return_value=saved)
    monkeypatch.setattr(module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(module.ArtifactService, "create_artifact_with_context", persist)
    runtime = build_tool_runtime_context(
        call_id="call_create",
        conversation_id="conv_create",
        message_id="part_create",
        agent_id="agent_create",
        user_id="writer",
    )
    yield saved, db, catalog, persist, runtime
    clear_context()


@pytest.mark.parametrize(
    "condition",
    ["read_only", "unassigned", "wrong_format", "multiple", "truncated", "wrong_review", "mixed", "revision"],
)
async def test_invalid_export_never_persists_source(creation, condition):
    _, db, catalog, persist, runtime = creation
    set_runtime_resources(catalog)
    xml = "<report><title>Sales</title><content>Quarterly</content></report>"
    if condition == "read_only":
        db.verify_conversation_access.return_value = False
    elif condition == "unassigned":
        catalog.artifacts.clear()
    elif condition == "multiple":
        xml += xml
    elif condition == "revision":
        xml = xml.replace("<report>", '<report id="art_existing">')
    elif condition == "mixed":
        xml += "<draft_email></draft_email>"
    elif condition == "truncated":
        xml = xml[:-1]
    with pytest.raises(ToolError):
        await module.save_action_input(
            xml,
            runtime=runtime,
            tool_name="wait_for_artifact_response" if condition == "wrong_review" else "save_as_file",
            export_format={"wrong_format": "csv", "wrong_review": None}.get(condition, "pdf"),
        )
    persist.assert_not_awaited()


async def test_export_uses_bound_catalog_and_respects_narrower_tool_scope(creation):
    saved, _, catalog, persist, runtime = creation
    set_runtime_resources(catalog)
    xml = "<report><title>Sales</title><content>Quarterly</content></report>"
    restricted = replace(runtime, resources=replace(runtime.resources, artifacts=()))
    with pytest.raises(ToolError) as denied:
        await module.save_action_input(xml, runtime=restricted, tool_name="save_as_file", export_format="pdf")
    assert denied.value.error_type == "ArtifactNotCreatable"
    persist.assert_not_awaited()
    result = await module.save_action_input(xml, runtime=runtime, tool_name="save_as_file", export_format="pdf")
    assert result.id == saved.id
    assert persist.await_args.kwargs["content"] == {"title": "Sales", "content": "Quarterly"}
