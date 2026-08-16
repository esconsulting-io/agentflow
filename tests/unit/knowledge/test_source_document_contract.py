import importlib.util
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from framework.knowledge.base import BaseKnowledgeSource, SourceDocumentUnavailableError
from framework.knowledge.chunking import BaseChunker, ChunkingOverrides, get_document_type_config
from framework.knowledge.sources.file import FileKnowledgeSource
from framework.knowledge.sources.website import WebsiteKnowledgeSource

pytestmark = pytest.mark.unit


class _EmptySource(BaseKnowledgeSource):
    async def load(self):
        if False:
            yield None


def _url_source_class():
    module_path = Path("framework/knowledge/sources/url.py")
    spec = importlib.util.spec_from_file_location("_source_document_contract_url_source", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.UrlKnowledgeSource


def test_source_document_contract_rejects_missing_document() -> None:
    source = _EmptySource()

    with pytest.raises(SourceDocumentUnavailableError, match="did not publish"):
        source.get_source_document("https://example.test")


def test_source_document_contract_rejects_conflicting_publication() -> None:
    source = _EmptySource()
    source._record_source_document("https://example.test", "first extraction")

    with pytest.raises(ValueError, match="published more than once"):
        source._record_source_document("https://example.test", "second extraction")


@pytest.mark.asyncio
async def test_url_loader_publishes_extraction_before_chunking(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _url_source_class()(
        ["https://example.test"],
        chunking_config=get_document_type_config("url"),
        kb_metadata={"source_file": "caller-controlled-value"},
    )

    async def fetch(_session, url: str):
        assert url == "https://example.test"
        return "Exact extracted URL content", {"title": "Example"}

    async def chunk(content: str, source_file: str, metadata: dict, *, enable_llm_enrichment: bool):
        assert source.get_source_document(source_file).content == content
        assert metadata["source_file"] == "https://example.test"
        assert enable_llm_enrichment is False
        return [
            SimpleNamespace(id="chunk", content="transformed chunk", metadata={}, token_count=2, character_count=17)
        ]

    monkeypatch.setattr(source, "_fetch_url_content", fetch)
    monkeypatch.setattr(source.chunker, "chunk_text_with_metadata", chunk)

    documents = [document async for document in source.load()]

    assert len(documents) == 1
    assert source.get_source_document("https://example.test").content == "Exact extracted URL content"


@pytest.mark.asyncio
async def test_website_loader_publishes_each_extraction_before_chunking(monkeypatch: pytest.MonkeyPatch) -> None:
    source = WebsiteKnowledgeSource(
        "https://example.test",
        chunking_config=get_document_type_config("website"),
        kb_metadata={"source_file": "caller-controlled-value"},
    )

    async def crawl():
        return {"https://example.test/page": ("Exact extracted page content", {"depth": 1})}

    async def chunk(content: str, _source_file, metadata: dict, *, enable_llm_enrichment: bool):
        source_file = metadata["source_file"]
        assert source.get_source_document(source_file).content == content
        assert source_file == "https://example.test/page"
        assert enable_llm_enrichment is False
        return [
            SimpleNamespace(id="chunk", content="transformed chunk", metadata={}, token_count=2, character_count=17)
        ]

    monkeypatch.setattr(source, "_crawl_website", crawl)
    monkeypatch.setattr(source.chunker, "chunk_text_with_metadata", chunk)

    documents = [document async for document in source.load()]

    assert len(documents) == 1
    assert source.get_source_document("https://example.test/page").content == "Exact extracted page content"


@pytest.mark.asyncio
async def test_file_loader_publishes_exact_path_before_chunking(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "source.txt"
    source_path.write_text("Exact local source bytes")
    source = FileKnowledgeSource(
        [str(source_path)],
        chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=0.15),
        kb_metadata={"source_file": "caller-controlled-value"},
    )

    async def chunk(self, content: str, file_path: str, metadata: dict, *, enable_llm_enrichment: bool):
        source_document = source.get_source_document(file_path)
        assert source_document.local_path == source_path
        assert content == "Exact local source bytes"
        assert metadata["source_file"] == str(source_path)
        assert enable_llm_enrichment is False
        return [
            SimpleNamespace(
                id="chunk", content="transformed chunk", metadata=metadata, token_count=2, character_count=17
            )
        ]

    monkeypatch.setattr(BaseChunker, "chunk_text_with_metadata", chunk)

    documents = [document async for document in source.load()]

    assert len(documents) == 1
    assert source.get_source_document(str(source_path)).local_path == source_path


@pytest.mark.asyncio
async def test_file_loader_gives_archive_member_a_stable_source_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("nested/report.txt", "Exact archive member bytes")

    source = FileKnowledgeSource(
        [str(archive_path)],
        chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=0.15),
    )
    stable_source_file = f"{archive_path}!/nested/report.txt"

    async def chunk(self, content: str, local_path: str, metadata: dict, *, enable_llm_enrichment: bool):
        source_document = source.get_source_document(stable_source_file)
        assert source_document.local_path == Path(local_path)
        assert content == "Exact archive member bytes"
        assert metadata["source_file"] == stable_source_file
        assert enable_llm_enrichment is False
        return [
            SimpleNamespace(
                id="chunk", content="transformed chunk", metadata=metadata, token_count=2, character_count=17
            )
        ]

    monkeypatch.setattr(BaseChunker, "chunk_text_with_metadata", chunk)

    documents = [document async for document in source.load()]

    assert len(documents) == 1
    assert documents[0].metadata["source_file"] == stable_source_file
