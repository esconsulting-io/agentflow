"""Protect exact large-artifact reads, snapshot consistency, and conversation isolation."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.models.executable import EventType
from framework.tools import result_serialization
from framework.tools.result_serialization import tool_result_to_json_string
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal.cached_result import get_cached_result
from tools.internal.read_artifact import read_artifact


def _runtime(conversation_id="conv_qa"):
    return build_tool_runtime_context(call_id="call_read", conversation_id=conversation_id, user_id="reader")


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

    monkeypatch.setattr("framework.services.artifact_service.ArtifactService.get_artifact", get_artifact)
    monkeypatch.setattr(
        "tools.internal.read_artifact.get_database",
        AsyncMock(return_value=SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))),
    )
    return artifact, lookups


@pytest.mark.asyncio
async def test_large_artifact_pages_reconstruct_every_value_without_history_truncation(saved_artifact):
    artifact, lookups = saved_artifact
    artifact.content = {
        "html": '<p data-account="Northstar">$120,000 · 68% — café</p>\n' * 350,
        "rows": [{"label": f"Account {i}", "value": i / 100} for i in range(100)],
        "metadata": {"preserved": True, "nullable": None},
    }
    with pytest.raises(ToolError) as error:
        await get_cached_result(artifact.id, runtime=_runtime())
    assert error.value.error_type == "CachedResultTooLarge"
    fragments = []
    offset = 0
    content_hash = None
    while True:
        page = await read_artifact(artifact.id, offset=offset, content_hash=content_hash, runtime=_runtime())
        assert json.loads(tool_result_to_json_string(page)) == page
        assert page["artifact_id"] == artifact.id
        assert page["artifact_type"] == "magazine"
        assert page["offset"] == offset
        if content_hash is not None:
            assert page["content_hash"] == content_hash
        content_hash = page["content_hash"]
        fragments.append(page["content_fragment"])
        offset = page["next_offset"]
        if offset is None:
            break
    assert json.loads("".join(fragments)) == artifact.content
    assert len("".join(fragments)) == page["total_chars"]
    assert lookups == [artifact.id] * (len(fragments) + 1)


@pytest.mark.asyncio
async def test_changed_content_cannot_be_combined_with_a_previous_page(saved_artifact):
    artifact, _ = saved_artifact
    first = await read_artifact(artifact.id, limit=8, runtime=_runtime())
    artifact.content["title"] = "Changed by user"
    with pytest.raises(ToolError) as error:
        await read_artifact(
            artifact.id, offset=first["next_offset"], content_hash=first["content_hash"], runtime=_runtime()
        )
    assert error.value.error_type == "ArtifactContentChanged"
    restarted = await read_artifact(artifact.id, runtime=_runtime())
    assert json.loads(restarted["content_fragment"]) == artifact.content
    assert restarted["next_offset"] is None
    assert restarted["content_hash"] != first["content_hash"]


@pytest.mark.asyncio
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
        {"offset": -1},
        {"offset": True},
        {"offset": "1"},
        {"limit": 0},
        {"limit": 8193},
        {"limit": 2.5},
        {"content_hash": "not-a-hash"},
        {"artifact_id": " art_qa"},
    ],
)
@pytest.mark.asyncio
async def test_malformed_page_arguments_fail_before_storage_lookup(saved_artifact, arguments):
    _, lookups = saved_artifact
    events = [
        event async for event in read_artifact.get().run({"artifact_id": "art_qa", **arguments}, runtime=_runtime())
    ]
    error = next(event for event in events if event.type == EventType.ERROR)
    assert error.content["error_type"] == "ToolValidationError"
    assert lookups == []


@pytest.mark.asyncio
async def test_continuation_requires_a_hash_and_rejects_offsets_after_the_end(saved_artifact):
    artifact, lookups = saved_artifact
    with pytest.raises(ToolError, match="content_hash is required"):
        await read_artifact(artifact.id, offset=1, runtime=_runtime())
    assert lookups == []
    first = await read_artifact(artifact.id, runtime=_runtime())
    with pytest.raises(ToolError, match="offset exceeds total_chars"):
        await read_artifact(
            artifact.id,
            offset=first["total_chars"] + 1,
            content_hash=first["content_hash"],
            runtime=_runtime(),
        )


@pytest.mark.asyncio
async def test_page_that_exceeds_history_budget_is_rejected_instead_of_silently_truncated(saved_artifact, monkeypatch):
    artifact, _ = saved_artifact
    artifact.content["html"] = "x" * 3000
    monkeypatch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", 1000)
    with pytest.raises(ToolError) as error:
        await read_artifact(artifact.id, limit=1024, runtime=_runtime())
    assert error.value.error_type == "ArtifactPageTooLarge"
    page = await read_artifact(artifact.id, limit=128, runtime=_runtime())
    assert page["next_offset"] == 128
    assert json.loads(tool_result_to_json_string(page)) == page


async def test_field_pages_use_the_whole_document_version(saved_artifact):
    artifact, _ = saved_artifact
    artifact.content = {"title": "Original", "html": "東京\n  Keep whitespace.\n" * 600}
    page = await read_artifact(artifact.id, path="/html", limit=4096, runtime=_runtime())
    assert page["path"] == "/html"
    assert page["content_fragment"] == json.dumps(artifact.content["html"], ensure_ascii=False)[:4096]
    artifact.content["title"] = "Concurrent change outside selected field"
    with pytest.raises(ToolError) as error:
        await read_artifact(
            artifact.id, path="/html", offset=page["next_offset"], content_hash=page["content_hash"], runtime=_runtime()
        )
    assert error.value.error_type == "ArtifactContentChanged"


@pytest.mark.parametrize("user_id", [None, "revoked-reader"])
async def test_missing_or_revoked_reader_cannot_load_artifact(saved_artifact, monkeypatch, user_id):
    artifact, lookups = saved_artifact
    verify = AsyncMock(return_value=False)
    database = AsyncMock(return_value=SimpleNamespace(verify_conversation_access=verify))
    monkeypatch.setattr("tools.internal.read_artifact.get_database", database)
    runtime = build_tool_runtime_context(call_id="call_denied", conversation_id="conv_qa", user_id=user_id)
    with pytest.raises(ToolError) as error:
        await read_artifact(artifact.id, runtime=runtime)
    assert error.value.error_type == "ArtifactReadForbidden"
    assert lookups == []
    if user_id:
        verify.assert_awaited_once_with("conv_qa", user_id, required_access_level="viewer")
    else:
        database.assert_not_awaited()
