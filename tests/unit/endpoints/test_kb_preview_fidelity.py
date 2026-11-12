"""Preview must chunk files with the same per-file strategy ingestion uses."""

import io
from pathlib import Path

from fastapi import UploadFile
import pytest

from app.endpoints.knowledge_bases import preview
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit

MARKDOWN_TEXT = "# Guide\n\nIntro paragraph about the rollout.\n\n## Setup\n\nInstall the tool and run it once.\n"


def _auth_user():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name="contoso"
    )


async def _preview_response(files: list[UploadFile], **overrides):
    params = {
        "chunk_size": 800,
        "overlap_percentage": 0.15,
        "chunk_overlap": None,
        "chunking_strategy": None,
        "enable_llm_enrichment": False,
        "kb_metadata": None,
        "max_files": 3,
        "max_chunks_per_file": 5,
        "stream": False,
        "flatten": False,
        "current_user": _auth_user(),
    }
    params.update(overrides)
    return await preview.preview_knowledge_base(files=files, **params)


@pytest.mark.asyncio
async def test_preview_and_ingestion_chunk_md_with_same_strategy(tmp_path: Path) -> None:
    md_path = tmp_path / "guide.md"
    md_path.write_text(MARKDOWN_TEXT)

    upload = UploadFile(file=io.BytesIO(MARKDOWN_TEXT.encode("utf-8")), filename="guide.md")
    response = await _preview_response([upload])

    preview_files = response["preview"]["files"]
    preview_strategies = {
        chunk["metadata"]["chunking_strategy"] for file_result in preview_files for chunk in file_result["chunks"]
    }

    kb = KnowledgeBase(
        name="preview-fidelity",
        description="",
        source_paths=[str(md_path)],
        source_type="file",
        chunk_size=800,
    )
    ingest_strategies = {doc.metadata["chunking_strategy"] async for doc in kb._create_source().load()}

    assert preview_strategies == {"markdown"}
    assert ingest_strategies == preview_strategies


@pytest.mark.asyncio
async def test_preview_and_ingestion_resolve_same_yaml_size_under_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto sizing twin: preview and ingestion both resolve the .md YAML size (1000)."""
    from framework.knowledge.sources import file as file_source

    real_resolve = file_source.resolve_chunking_config
    resolved_sizes: list[tuple[str, int]] = []

    def _spy(document_type: str, overrides):
        config = real_resolve(document_type, overrides)
        resolved_sizes.append((document_type, config.chunk_size))
        return config

    monkeypatch.setattr(file_source, "resolve_chunking_config", _spy)

    upload = UploadFile(file=io.BytesIO(MARKDOWN_TEXT.encode("utf-8")), filename="guide.md")
    response = await _preview_response([upload], chunk_size=None)
    preview_resolved = set(resolved_sizes)
    resolved_sizes.clear()

    assert response["preview"]["chunking"]["chunk_size"] is None
    assert response["preview"]["chunking"]["chunk_overlap"] is None

    md_path = tmp_path / "guide.md"
    md_path.write_text(MARKDOWN_TEXT)
    kb = KnowledgeBase(
        name="preview-fidelity-auto",
        description="",
        source_paths=[str(md_path)],
        source_type="file",
        chunk_size=None,
    )
    async for _doc in kb._create_source().load():
        pass

    assert preview_resolved == {("markdown", 1000)}
    assert set(resolved_sizes) == preview_resolved


@pytest.mark.asyncio
async def test_preview_surfaces_per_file_load_failure_as_warning() -> None:
    upload = UploadFile(file=io.BytesIO(b"this is not a spreadsheet"), filename="broken.xlsx")

    response = await _preview_response([upload])

    warnings = response["preview"]["warnings"]
    assert any("broken.xlsx" in warning for warning in warnings)
    assert response["preview"]["files"][0]["chunks"] == []


@pytest.mark.asyncio
async def test_preview_load_failure_warning_redacts_exception_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.knowledge.exceptions import IndexingError
    from framework.knowledge.sources import file as file_source

    redacted_value = "sk-" + "proj-" + "SECRET" * 5

    async def _leaky_extract(*_args, **_kwargs):
        raise IndexingError(
            f"Failed to extract 'leaky.md': upstream said credential={redacted_value}",
            document_path="leaky.md",
        )

    monkeypatch.setattr(file_source, "extract_file_document", _leaky_extract)
    upload = UploadFile(file=io.BytesIO(b"# heading\ncontent"), filename="leaky.md")

    response = await _preview_response([upload])

    warnings = response["preview"]["warnings"]
    assert any("leaky.md" in warning for warning in warnings)
    assert not any(redacted_value in warning for warning in warnings)
