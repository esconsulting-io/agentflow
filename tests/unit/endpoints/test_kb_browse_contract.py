from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.knowledge_bases import browse


async def test_browse_content_preserves_source_and_viewer_locator(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = "11111111-1111-1111-1111-111111111111"
    chunk = SimpleNamespace(
        id="chunk-1",
        content="Indexed notes",
        metadata={
            "source_file": "notes.txt",
            "document_id": "doc-1",
            "s3_key": "knowledge_bases/notes.txt",
            "chunk_index": 0,
        },
    )
    kb = SimpleNamespace(
        id=kb_id,
        source_type="file",
        vector_db_type="pgvector",
        vector_db=SimpleNamespace(fetch_chunk_page=AsyncMock(return_value=(1, [chunk]))),
    )
    monkeypatch.setattr(browse, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(browse, "runtime_denied_managed_file_document_ids", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(browse, "runtime_denied_managed_file_names", lambda *_args, **_kwargs: [])

    response = await browse.browse_kb_content(
        request=SimpleNamespace(),
        knowledge_base_id=kb_id,
        page=1,
        page_size=20,
        source_file=None,
        cursor=None,
        current_user=SimpleNamespace(tenant_name="t", user_id="u"),
    )

    chunk_response = response.chunks[0]
    assert chunk_response.source_file == "notes.txt"
    assert chunk_response.document_id == "doc-1"
    assert chunk_response.viewer_locator.model_dump() == {
        "source": "knowledge_base",
        "kb_id": kb_id,
        "document_id": "doc-1",
    }


async def test_browse_content_continues_from_the_last_returned_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = "11111111-1111-1111-1111-111111111111"
    chunks = [
        SimpleNamespace(
            id=f"chunk-{i}",
            content="Indexed notes",
            metadata={"source_file": "notes.txt", "document_id": "doc-1", "s3_key": "k", "chunk_index": i},
        )
        for i in range(3)
    ]
    fetch = AsyncMock(side_effect=[(3, chunks), (3, chunks[2:])])
    kb = SimpleNamespace(
        id=kb_id, source_type="file", vector_db_type="pgvector", vector_db=SimpleNamespace(fetch_chunk_page=fetch)
    )
    monkeypatch.setattr(browse, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(browse, "runtime_denied_managed_file_document_ids", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(browse, "runtime_denied_managed_file_names", lambda *_args, **_kwargs: [])
    user = SimpleNamespace(tenant_name="t", user_id="u")

    async def read(cursor: str | None, source_file: str | None = None):
        return await browse.browse_kb_content(
            request=SimpleNamespace(),
            knowledge_base_id=kb_id,
            current_user=user,
            page=1,
            page_size=2,
            source_file=source_file,
            cursor=cursor,
        )

    first = await read(None)
    assert [chunk.id for chunk in first.chunks] == ["chunk-0", "chunk-1"]
    assert first.has_next and first.next_cursor is not None
    second = await read(first.next_cursor)
    assert fetch.await_args.kwargs["after_chunk_id"] == "chunk-1"
    assert [chunk.id for chunk in second.chunks] == ["chunk-2"]
    assert second.next_cursor is None and not second.has_next and second.has_previous

    # A cursor issued for the whole KB cannot continue a per-file listing.
    with pytest.raises(ApiError) as mismatched:
        await read(first.next_cursor, source_file="notes.txt")
    assert mismatched.value.status_code == 400
