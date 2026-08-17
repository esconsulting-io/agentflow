from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

from fastapi import UploadFile
import pytest

from app.endpoints.knowledge_bases import preview

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_preview_surfaces_extraction_failure_instead_of_silent_empty_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoLLM:
        @staticmethod
        def get(*_args: object, **_kwargs: object) -> object:
            raise ValueError("LLM suggestions disabled in test")

    monkeypatch.setattr(preview, "ServiceRegistry", _NoLLM)

    payload = await preview.preview_knowledge_base(
        files=[UploadFile(file=io.BytesIO(b"this is not a spreadsheet"), filename="bad.xlsx")],
        chunk_size=800,
        overlap_percentage=0.15,
        chunk_overlap=None,
        chunking_strategy=None,
        enable_llm_enrichment=False,
        kb_metadata=None,
        max_files=3,
        max_chunks_per_file=5,
        stream=False,
        flatten=False,
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    file_result = payload["preview"]["files"][0]
    assert file_result["chunks"] == []
    assert file_result["error"]
    assert any("bad.xlsx" in warning for warning in payload["preview"]["warnings"])


@pytest.mark.asyncio
async def test_materialized_preview_uploads_return_cleanup_handles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _save_temp_file(data: bytes, *, suffix: str, prefix: str) -> str:
        path = tmp_path / f"{prefix}upload{suffix}"
        path.write_bytes(data)
        return str(path)

    monkeypatch.setattr(preview, "save_temp_file", _save_temp_file)

    paths, temp_files, temp_dirs = await preview._materialize_uploads(
        [UploadFile(file=io.BytesIO(b"hello"), filename="note.txt")]
    )

    assert paths == [{"path": str(tmp_path / "kb_preview_upload.txt"), "original_name": "note.txt"}]
    assert temp_files == [str(tmp_path / "kb_preview_upload.txt")]
    assert temp_dirs == []
    assert Path(temp_files[0]).exists()

    preview._cleanup_preview_materialized(temp_files, temp_dirs)

    assert temp_files == []
    assert not (tmp_path / "kb_preview_upload.txt").exists()


def test_base_preview_suggestions_keeps_sse_payload_compatible() -> None:
    suggestions = preview._base_preview_suggestions(
        {"title", "keywords"},
        {"title", "summary"},
        enable_llm_enrichment=False,
        include_extended_fields=False,
    )

    assert suggestions == {
        "kb_metadata_keys": ["keywords", "title"],
        "multi_vector_fields": ["title", "summary"],
        "llm_enrichment_recommended": True,
    }


def test_base_preview_suggestions_includes_extended_fields_for_json_preview() -> None:
    suggestions = preview._base_preview_suggestions(
        {"title"},
        {"title"},
        enable_llm_enrichment=False,
    )

    assert suggestions["kb_description"] is None
    assert suggestions["metadata_suggestions"] == []
