"""KB text-extraction contracts: full spreadsheet indexing, docx heading detection, loud per-file failures."""

from pathlib import Path
import re
from types import SimpleNamespace

import docx as docx_lib
import pytest

from framework.knowledge.chunking import BaseChunker, ChunkingOverrides
from framework.knowledge.exceptions import IndexingError
from framework.knowledge.sources.docx import read_docx
from framework.knowledge.sources.file import FileKnowledgeSource
from framework.knowledge.sources.xlsx import read_excel

pytestmark = pytest.mark.unit


def _chunking_overrides() -> ChunkingOverrides:
    return ChunkingOverrides(chunk_size=200, overlap=0.25)


def _write_metrics_xlsx(xlsx_path: Path) -> None:
    import pandas as pd

    cities = pd.DataFrame({"city": [f"city-{i:02d}" for i in range(50)], "population": [1000 + i for i in range(50)]})
    products = pd.DataFrame({"product": [f"sku-{i:02d}" for i in range(50)], "price": [i * 1.5 for i in range(50)]})
    with pd.ExcelWriter(xlsx_path) as writer:
        cities.to_excel(writer, sheet_name="Cities", index=False)
        products.to_excel(writer, sheet_name="Products", index=False)


@pytest.mark.asyncio
async def test_excel_ingestion_serializes_all_loaded_rows(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "metrics.xlsx"
    _write_metrics_xlsx(xlsx_path)

    content, metadata = await read_excel(str(xlsx_path))

    # Every loaded row is serialized, not a 10-row preview.
    assert "city-40" in content
    assert "sku-49" in content
    # The pandas positional index is not serialized (rows must not be prefixed with 0..N).
    assert not re.search(r"^\s*\d+\s+city-", content, re.MULTILINE)
    # Rows are compact CSV lines, not fixed-width columns padded to the widest cell.
    assert "city-07,1007" in content
    assert metadata["sheet_count"] == 2


@pytest.mark.asyncio
async def test_docx_short_paragraphs_stay_body_text(tmp_path: Path) -> None:
    document = docx_lib.Document()
    document.add_heading("Quarterly Report", level=1)
    document.add_paragraph("Revenue grew 12%.")
    document.add_paragraph("Revenue grew 12%.")
    docx_path = tmp_path / "report.docx"
    document.save(str(docx_path))

    content, _ = await read_docx(str(docx_path))

    # Heading style becomes a markdown heading; short body paragraphs do not.
    assert "## Quarterly Report" in content
    assert "## Revenue grew 12%." not in content
    # A repeated short paragraph is kept, not deduplicated away.
    assert content.count("Revenue grew 12%.") == 2


def test_indexing_errors_stay_per_kb_during_system_kb_reindex() -> None:
    """A corrupt source now raises IndexingError; the reindex loop must report it per KB, not abort the sync."""
    from framework.knowledge.system_kbs import _best_effort_reindex_exception_types

    assert issubclass(IndexingError, _best_effort_reindex_exception_types())


@pytest.mark.asyncio
async def test_corrupt_excel_file_fails_the_load_and_names_the_file(tmp_path: Path) -> None:
    import pandas as pd

    good_path = tmp_path / "good.xlsx"
    pd.DataFrame({"a": [1, 2]}).to_excel(good_path, index=False)
    bad_path = tmp_path / "bad.xlsx"
    bad_path.write_bytes(b"this is not a spreadsheet")

    source = FileKnowledgeSource(paths=[str(good_path), str(bad_path)], chunking_overrides=_chunking_overrides())

    with pytest.raises(IndexingError, match="bad.xlsx"):
        _ = [document async for document in source.load()]


@pytest.mark.asyncio
async def test_excel_chunk_metadata_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    xlsx_path = tmp_path / "metrics.xlsx"
    _write_metrics_xlsx(xlsx_path)

    source = FileKnowledgeSource(paths=[str(xlsx_path)], chunking_overrides=_chunking_overrides())

    async def chunk(self, content: str, file_path: str, metadata: dict, *, enable_llm_enrichment: bool):
        assert enable_llm_enrichment is False
        return [SimpleNamespace(id="chunk", content=content, metadata=metadata, token_count=2, character_count=17)]

    monkeypatch.setattr(BaseChunker, "chunk_text_with_metadata", chunk)

    documents = [document async for document in source.load()]

    assert len(documents) == 1
    metadata = documents[0].metadata
    assert metadata["source_file"] == str(xlsx_path)
    assert metadata["source_type"] == "excel"
    assert metadata["file_name"] == "metrics.xlsx"
    assert metadata["file_extension"] == ".xlsx"
    assert metadata["sheet_count"] == 2
    assert [sheet["sheet_name"] for sheet in metadata["sheets"]] == ["Cities", "Products"]
    assert metadata["chunking_strategy"] == "recursive"
    assert metadata["token_count"] == 2
    assert metadata["character_count"] == 17
