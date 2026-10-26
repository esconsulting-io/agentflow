from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints.knowledge_bases import browse

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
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
        id=kb_id,
        page=1,
        page_size=20,
        source_file=None,
        flatten=False,
        current_user=SimpleNamespace(),
    )

    chunk_response = response["chunks"][0]
    assert chunk_response["source_file"] == "notes.txt"
    assert chunk_response["document_id"] == "doc-1"
    assert chunk_response["viewer_locator"] == {
        "source": "knowledge_base",
        "kb_id": kb_id,
        "document_id": "doc-1",
    }
