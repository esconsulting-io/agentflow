from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentflow_core.attachments import ingestion
from agentflow_core.context.tool_context import clear_context, set_tenant_context
from agentflow_core.extensions.api import attachments
from agentflow_core.observability.usage_context import set_agent_id


@pytest.mark.parametrize("with_agent", [False, True])
async def test_attachment_storage_uses_execution_tenant_and_agent(monkeypatch, with_agent):
    agent_id = str(uuid4()) if with_agent else None
    file_id = str(uuid4())
    stored = {"file_id": file_id, "name": "report.txt", "size": 7, "content_type": "text/plain"}
    ingest = AsyncMock(return_value=stored)
    monkeypatch.setattr(ingestion, "ingest_bytes", ingest)
    clear_context()
    set_tenant_context("tenant-alpha")
    set_agent_id(agent_id)

    result = await attachments.store_attachment_bytes(
        b"report\n", filename="report.txt", content_type="text/plain", source="tool"
    )

    assert result == stored
    ingest.assert_awaited_once_with(
        content_bytes=b"report\n",
        filename="report.txt",
        content_type="text/plain",
        source="tool",
        conversation_id=None,
        agent_id=agent_id or "universal",
        tenant="tenant-alpha",
    )


async def test_attachment_metadata_read_is_bound_to_execution_tenant(monkeypatch):
    file_id = str(uuid4())
    metadata = {"file_id": file_id, "original_name": "report.txt"}
    read = AsyncMock(return_value=metadata)
    monkeypatch.setattr(ingestion, "get_attachment_metadata", read)
    clear_context()
    set_tenant_context("tenant-beta")

    assert await attachments.get_attachment_metadata(file_id) == metadata
    read.assert_awaited_once_with(file_id, tenant="tenant-beta")


async def test_attachment_access_without_tenant_never_reaches_storage(monkeypatch):
    read = AsyncMock()
    write = AsyncMock()
    monkeypatch.setattr(ingestion, "get_attachment_metadata", read)
    monkeypatch.setattr(ingestion, "ingest_bytes", write)
    clear_context()

    with pytest.raises(RuntimeError, match="^attachment access needs an active tenant context$"):
        await attachments.get_attachment_metadata(str(uuid4()))
    with pytest.raises(RuntimeError, match="^attachment access needs an active tenant context$"):
        await attachments.store_attachment_bytes(
            b"report", filename="report.txt", content_type="text/plain", source="tool"
        )

    read.assert_not_awaited()
    write.assert_not_awaited()


async def test_attachment_bytes_are_parsed_as_the_declared_file_type():
    result = await attachments.parse_attachment_bytes(b'{"answer": 42}', file_type=attachments.FileType.JSON)
    assert result["text"].split("\n\n", 1)[1] == '{\n  "answer": 42\n}'
    assert result["summary"] == "JSON file"
