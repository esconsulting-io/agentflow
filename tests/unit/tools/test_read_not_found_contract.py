"""Production-regression coverage for read_file / read_kb_document NOT_FOUND.

LLM Obs: agents invent slug/hex document ids and pass entity UUIDs as
``read_file`` paths, then retry blindly on opaque ToolError misses.

Deletion test: if misses lose typed NOT_FOUND or next-step guidance, fail.

Exercise ``Tool.run`` (prod boundary). See ``docs/tool-regression-testing.md``
when present.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import clear_context
from framework.knowledge import document_access
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.basic import file_operations

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_ENTITY_UUID = "e9971534-c1a8-44af-ac9e-00ad4c07ac59"
_READ_FILE = file_operations.read_file.get()
_READ_KB = file_operations.read_kb_document.get()


@pytest.fixture(autouse=True)
def _bind_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        agent_id="agent-main",
        is_tenant_admin=True,
    )
    monkeypatch.setattr(file_operations, "TOOL_WORKSPACE_BASE", tmp_path)
    yield
    clear_context()


async def _run(tool, arguments: dict) -> list:
    return [
        event
        async for event in tool.run(
            input=json.dumps(arguments),
            runtime=build_tool_runtime_context(call_id="read_not_found_contract"),
            stream=True,
            verbose=False,
        )
    ]


def _error(events: list) -> dict:
    errors = [event for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1, f"expected one ERROR, got {[e.type for e in events]}"
    content = errors[0].content
    assert isinstance(content, dict)
    return content


async def test_read_file_unknown_uuid_is_not_found_with_exact_identifier_guidance(
    monkeypatch: pytest.MonkeyPatch,
):
    """Prod: entity UUID as path soft-confused agents; must fail with next step."""

    monkeypatch.setattr(file_operations, "get_attachment_metadata", AsyncMock(return_value=None))

    error = _error(await _run(_READ_FILE, {"path": _ENTITY_UUID}))
    message = str(error.get("error_message") or error)

    assert error.get("error_type") == "NOT_FOUND"
    assert "Attachment not found for UUID" in message
    assert "exact file_id" in message
    assert "kb://" in message
    assert "search_attachments" not in message


async def test_read_file_missing_workspace_path_is_not_found_with_next_step():
    """Prod: missing workspace path was wrapped as generic ToolError."""

    secret_path = "password=caller-controlled-diagnostic.txt"
    error = _error(await _run(_READ_FILE, {"path": secret_path}))
    message = str(error.get("error_message") or error)

    assert error.get("error_type") == "NOT_FOUND"
    assert "Workspace file not found" in message
    assert "exact relative path" in message
    assert secret_path not in message
    assert "search_attachments" not in message


async def test_read_file_invalid_workspace_path_is_validation_error():
    """Path-shape rejects must stay typed — not a generic wrap of ValueError."""

    error = _error(await _run(_READ_FILE, {"path": "/etc/passwd"}))
    message = str(error.get("error_message") or error)

    assert error.get("error_type") == "VALIDATION_ERROR"
    assert "relative" in message.lower()


async def test_read_kb_document_miss_is_not_found_with_exact_source_guidance(monkeypatch: pytest.MonkeyPatch):
    """Prod: invented slug/hex ids got opaque 'KB document not found'."""

    monkeypatch.setattr(
        document_access,
        "get_database",
        AsyncMock(return_value=AsyncMock(get_knowledge_bases=AsyncMock(return_value=[]))),
    )

    error = _error(await _run(_READ_KB, {"source": "kb://kb-assigned/deadbeefcafebabe"}))
    message = str(error.get("error_message") or error)

    assert error.get("error_type") == "NOT_FOUND"
    assert "KB document not found" in message
    assert "exact source URI" in message
    assert "retrieval" not in message
    assert "list_knowledge_bases" not in message


async def test_read_kb_document_accepts_returned_encoded_source_beyond_workspace_path_limit(monkeypatch):
    """Opaque document IDs expand when encoded; a KB URI is not a 512-character workspace path."""
    from framework.knowledge.citation_locator import build_kb_document_locator

    document_id = "档" * 100
    source = build_kb_document_locator(_ENTITY_UUID, document_id)
    reader = AsyncMock(return_value="source text")
    monkeypatch.setattr(file_operations, "_read_kb_document", reader)
    events = await _run(_READ_KB, {"source": source})
    assert not [event for event in events if event.type == EventType.ERROR]
    terminal = [event for event in events if event.type == EventType.END]
    assert len(terminal) == 1
    assert terminal[0].content["result"] == "source text"
    reader.assert_awaited_once_with(_ENTITY_UUID, document_id, max_lines=0, start_line=1, tool_name="read_kb_document")
