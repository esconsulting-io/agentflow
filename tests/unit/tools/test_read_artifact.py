"""Protect exact large-artifact reads, snapshot consistency, and conversation isolation."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.bundled.tools.internal.read_artifact import read_artifact
from agentflow_core.database.base import ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.models.executable import EventType
from agentflow_core.tools.result_serialization import tool_result_to_json_string
from agentflow_core.tools.runtime_context import build_tool_runtime_context


def _runtime(conversation_id="conv_qa", result_budget_tokens=60_000):
    return build_tool_runtime_context(
        call_id="call_read",
        conversation_id=conversation_id,
        user_id="reader",
        result_model="anthropic/claude-sonnet-4-5",
        result_budget_tokens=result_budget_tokens,
    )


@pytest.fixture
def saved_artifact(monkeypatch):
    artifact = ArtifactData(
        id="art_qa",
        conversation_id="conv_qa",
        artifact_type="magazine",
        content={"html": "", "title": "QA"},
    )
    lookups = []

    async def get_artifact(artifact_id):
        lookups.append(artifact_id)
        return artifact

    monkeypatch.setattr("agentflow_core.artifacts.artifact_service.ArtifactService.get_artifact", get_artifact)
    monkeypatch.setattr(
        "agentflow_core.bundled.tools.internal.read_artifact.ConversationGrantStore", lambda owner: owner
    )
    monkeypatch.setattr(
        "agentflow_core.bundled.tools.internal.read_artifact.get_database",
        AsyncMock(return_value=SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))),
    )
    return artifact, lookups


async def test_a_large_artifact_is_read_whole_in_one_call_with_its_content_hash(saved_artifact):
    """Fails when a read returns less than the complete saved content or a hash other than the whole document's."""
    artifact, lookups = saved_artifact
    artifact.content = {
        "html": '<p data-account="Northstar">$120,000 · 68% — café</p>\n' * 350,
        "rows": [{"label": f"Account {i}", "value": i / 100} for i in range(100)],
        "metadata": {"preserved": True, "nullable": None},
    }
    result = await read_artifact(artifact.id, runtime=_runtime())
    assert json.loads(tool_result_to_json_string(result)) == result
    assert (result["artifact_id"], result["artifact_type"], result["content"]) == (
        artifact.id,
        "magazine",
        artifact.content,
    )
    assert result["content_hash"] == canonical_json_hash(artifact.content)
    field = await read_artifact(artifact.id, path="/html", runtime=_runtime())
    assert (field["content"], field["content_hash"]) == (artifact.content["html"], result["content_hash"])
    assert lookups == [artifact.id, artifact.id]


async def test_artifact_from_another_conversation_does_not_disclose_content_or_hash(saved_artifact):
    artifact, _ = saved_artifact
    with pytest.raises(ToolError) as error:
        await read_artifact(artifact.id, runtime=_runtime("conv_other"))
    assert error.value.error_type == "ArtifactNotFound"
    assert error.value.message == "Artifact 'art_qa' not found in this conversation."
    assert error.value.details == {}


@pytest.mark.parametrize(
    "arguments",
    [
        {"artifact_id": " art_qa"},
        {"path": "no-leading-slash"},
    ],
)
async def test_malformed_page_arguments_fail_before_storage_lookup(saved_artifact, arguments):
    _, lookups = saved_artifact
    events = [
        event async for event in read_artifact.get().run({"artifact_id": "art_qa", **arguments}, runtime=_runtime())
    ]
    error = next(event for event in events if event.type == EventType.ERROR)
    assert error.content["error_type"] == "ToolValidationError"
    assert lookups == []


@pytest.mark.parametrize("user_id", [None, "revoked-reader"])
async def test_missing_or_revoked_reader_cannot_load_artifact(saved_artifact, monkeypatch, user_id):
    artifact, lookups = saved_artifact
    verify = AsyncMock(return_value=False)
    database = AsyncMock(return_value=SimpleNamespace(verify_conversation_access=verify))
    monkeypatch.setattr(
        "agentflow_core.bundled.tools.internal.read_artifact.ConversationGrantStore", lambda owner: owner
    )
    monkeypatch.setattr("agentflow_core.bundled.tools.internal.read_artifact.get_database", database)
    runtime = build_tool_runtime_context(
        call_id="call_denied",
        conversation_id="conv_qa",
        user_id=user_id,
        result_model="anthropic/claude-sonnet-4-5",
        result_budget_tokens=60_000,
    )
    with pytest.raises(ToolError) as error:
        await read_artifact(artifact.id, runtime=runtime)
    assert error.value.error_type == "ArtifactReadForbidden"
    assert lookups == []
    if user_id:
        verify.assert_awaited_once_with("conv_qa", user_id, required_access_level="viewer")
    else:
        database.assert_not_awaited()
