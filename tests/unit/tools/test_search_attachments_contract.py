"""Production-regression coverage for ``search_attachments``.

LLM Obs (30d): soft-empty spans when agents passed attachment UUIDs as
``query`` (filename search) instead of looking up by id / reading content.

Deletion test: if UUID-as-query soft-searches again, or empty filters stop
returning list hits, these asserts fail.

Exercise ``Tool.run`` (prod boundary). See ``docs/tool-regression-testing.md``.
"""

from __future__ import annotations

import json

from fastapi import HTTPException
import pytest

from framework.context.tool_context import clear_context
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.basic import file_operations

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_FILE_UUID = "e9971534-c1a8-44af-ac9e-00ad4c07ac59"
_TOOL = file_operations.search_attachments.get()


@pytest.fixture(autouse=True)
def _bind_tenant_user():
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=True,
    )
    yield
    clear_context()


def _row(*, file_id: str, name: str) -> dict:
    return {
        "file_id": file_id,
        "original_name": name,
        "file_type": ".txt",
        "file_size": 12,
        "conversation_id": "conv-ok",
        "uploaded_at": "2026-07-13T18:50:09+00:00",
        "uploaded_by_user_id": canonical_test_user_id("auth0|owner"),
        "estimated_tokens": 3,
        "summary": f"Summary for {name}",
    }


async def _run(arguments: dict) -> list:
    return [
        event
        async for event in _TOOL.run(
            input=json.dumps(arguments),
            runtime=build_tool_runtime_context(call_id="search_attachments_contract"),
            stream=True,
            verbose=False,
        )
    ]


def _result_text(events: list) -> str:
    errors = [event for event in events if event.type == EventType.ERROR]
    assert not errors, f"unexpected ERROR: {[e.content for e in errors]}"
    end = next(event for event in events if event.type == EventType.END)
    assert end.content["success"] is True
    return end.content["result"]


def _error_content(events: list) -> dict:
    errors = [event for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1, f"expected one ERROR, got {[e.type for e in events]}"
    assert not any(event.type == EventType.END for event in events)
    content = errors[0].content
    assert isinstance(content, dict)
    return content


async def test_file_id_schema_uses_the_same_empty_string_omission_contract_as_other_filters():
    schema = _TOOL.input_schema_openai

    assert schema["properties"]["file_id"]["type"] == "string"
    assert "file_id" not in schema.get("required", [])


async def test_empty_string_filters_list_attachments(monkeypatch: pytest.MonkeyPatch):
    """Prod: agents pass "" for unused filters; must list hits, not soft-empty 'matching criteria'."""

    async def _search_attachment_files(**_kwargs):
        return [_row(file_id="11111111-1111-4111-8111-111111111111", name="report-final.md")]

    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)

    output = _result_text(await _run({"query": "", "file_type": "", "attachment_conversation_id": "", "file_id": ""}))

    assert "report-final.md" in output
    assert "matching your criteria" not in output
    assert "limit=10" in output


async def test_uuid_in_query_fails_loud_toward_file_id_or_read(monkeypatch: pytest.MonkeyPatch):
    """Prod: UUID-as-query returned soft empty; must fail with typed redirect."""

    async def _search_attachment_files(**_kwargs):
        raise AssertionError("filename search must not run when query is a UUID")

    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)

    error = _error_content(await _run({"query": _FILE_UUID}))
    message = str(error.get("error_message") or error)

    assert "file_id=" in message
    assert "read_file(" in message


async def test_file_id_returns_metadata_via_real_access_gate(monkeypatch: pytest.MonkeyPatch):
    """Exact UUID lookup is file_id — not filename query — and still authorizes."""
    metadata = _row(file_id=_FILE_UUID, name="standup-notes.txt")
    access_calls: list[str] = []

    async def _search_attachment_files(**_kwargs):
        raise AssertionError("file_id path must not call search_attachment_files")

    async def _get_attachment_metadata(file_id: str, tenant: str | None = None):
        assert file_id == _FILE_UUID
        assert tenant == "tenant-a"
        return metadata

    async def _require_conversation_access(conversation_id: str, user_id: str):
        access_calls.append(conversation_id)

    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )
    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(file_operations, "get_attachment_metadata", _get_attachment_metadata)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)

    output = _result_text(await _run({"file_id": _FILE_UUID}))

    assert "standup-notes.txt" in output
    assert _FILE_UUID in output
    assert "Found 1 attachment:" in output
    assert "limit=" not in output
    assert access_calls == ["conv-ok"]


async def test_file_id_denies_unauthorized_conversation(monkeypatch: pytest.MonkeyPatch):
    """file_id must not leak metadata the caller cannot read."""

    async def _get_attachment_metadata(file_id: str, tenant: str | None = None):
        return _row(file_id=file_id, name="private.txt") | {
            "conversation_id": "conv-private",
            "uploaded_by_user_id": canonical_test_user_id("auth0|other"),
        }

    async def _require_conversation_access(conversation_id: str, user_id: str):
        raise HTTPException(status_code=404, detail="not found")

    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )
    monkeypatch.setattr(file_operations, "get_attachment_metadata", _get_attachment_metadata)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)

    error = _error_content(await _run({"file_id": _FILE_UUID}))
    message = str(error.get("error_message") or error)

    assert "private.txt" not in message
    assert f"Attachment access denied for UUID '{_FILE_UUID}'" in message
