"""KB text-extraction contracts: full spreadsheet indexing, docx heading detection, loud per-file failures."""

from pathlib import Path
import re
from types import SimpleNamespace

import docx as docx_lib
import pytest

from agentflow_core.knowledge.chunking import BaseChunker, ChunkingOverrides
from agentflow_core.knowledge.source_files import SourceFileInput
from agentflow_core.knowledge.sources.docx import read_docx
from agentflow_core.knowledge.sources.file import FileKnowledgeSource, extract_file_bytes
from agentflow_core.knowledge_errors import IndexingError


def _chunking_overrides() -> ChunkingOverrides:
    return ChunkingOverrides(chunk_size=200, overlap=0.25)


@pytest.mark.parametrize("suffix", [".html", ".htm"])
async def test_uploaded_html_preserves_all_sections_and_table_columns_without_page_chrome(
    tmp_path: Path, suffix: str, monkeypatch
) -> None:
    from agentflow_core.knowledge.metadata_extractor import MetadataExtractor

    async def forbid_parent_metadata(*_args, **_kwargs):
        raise AssertionError("Metadata parsing escaped the owned child")

    monkeypatch.setattr(MetadataExtractor, "extract_metadata", forbid_parent_metadata)
    path = tmp_path / f"allocation{suffix}"
    original = """<html><head><title>Allocation handbook</title>
      <style>.cost { color: red; }</style></head>
      <body><nav>Navigation only: trial pricing</nav><script>const NAV_ONLY_COST = 999999;</script>
      <article><h1>Allocation</h1><p>Common charges are estimates, not guarantees.</p>
      <table><caption>Charges in USD</caption>
      <tr><th>Service</th><th>Baseline</th><th>Target</th></tr>
      <tr><td>Compute</td><td></td><td>9</td></tr></table></article>
      <article><h2>Regional charges</h2><p>Common charges are estimates, not guarantees.</p>
      <p>Final regional ceiling is 47 USD.</p>
      <img alt="Allocation chart: 3 business units" src="https://example.invalid/chart.png"></article>
      <footer><p>These estimates exclude taxes.</p></footer></body></html>"""
    path.write_text(original)
    source = FileKnowledgeSource([str(path)], chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=0.125))

    documents = [document async for document in source.load()]
    canonical = source.get_source_document(str(path)).content
    indexed = "\n".join(document.content for document in documents)

    assert canonical is not None
    assert canonical == await extract_file_bytes(path.read_bytes(), source_name=path.name)
    assert canonical.count("Common charges are estimates, not guarantees.") == 2
    for value in (
        "Charges in USD",
        "Service | Baseline | Target",
        "Compute |  | 9",
        "Final regional ceiling is 47 USD.",
        "Allocation chart: 3 business units",
        "These estimates exclude taxes.",
    ):
        assert value in canonical
        assert value in indexed
    for noise in ("NAV_ONLY_COST", "Navigation only", "color: red", "<html>", "https://example.invalid"):
        assert noise not in canonical
        assert noise not in indexed
    assert {document.metadata["source_type"] for document in documents} == {"html"}
    assert {document.metadata["chunking_strategy"] for document in documents} == {"markdown"}
    assert path.read_text() == original


async def test_uploaded_html_with_only_scripts_has_no_searchable_source_document(tmp_path: Path) -> None:
    path = tmp_path / "shell.html"
    path.write_text('<html><body><script>const pricing = "fiction";</script><nav>menu</nav></body></html>')
    source = FileKnowledgeSource([str(path)], chunking_overrides=_chunking_overrides())

    assert [document async for document in source.load()] == []
    from agentflow_core.knowledge.base import SourceDocumentUnavailableError

    with pytest.raises(SourceDocumentUnavailableError, match="did not publish"):
        source.get_source_document(str(path))


def _write_metrics_xlsx(xlsx_path: Path, *, rows: int = 50) -> None:
    import pandas as pd

    cities = pd.DataFrame(
        {"city": [f"city-{i:02d}" for i in range(rows)], "population": [1000 + i for i in range(rows)]}
    )
    products = pd.DataFrame({"product": [f"sku-{i:02d}" for i in range(rows)], "price": [i * 1.5 for i in range(rows)]})
    with pd.ExcelWriter(xlsx_path) as writer:
        cities.to_excel(writer, sheet_name="Cities", index=False)
        products.to_excel(writer, sheet_name="Products", index=False)


async def test_excel_ingestion_indexes_every_sheet_beyond_preview_row_limit(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "metrics.xlsx"
    _write_metrics_xlsx(xlsx_path, rows=1105)
    source = FileKnowledgeSource(paths=[str(xlsx_path)], chunking_overrides=_chunking_overrides())
    documents = [document async for document in source.load()]
    content = "\n".join(document.content for document in documents)
    metadata = documents[0].metadata

    # Every loaded row is serialized, not a 10-row preview.
    assert "city-40" in content
    assert "sku-49" in content
    assert "city-1104,2104" in content
    assert "sku-1104,1656.0" in content
    # The pandas positional index is not serialized (rows must not be prefixed with 0..N).
    assert not re.search(r"^\s*\d+\s+city-", content, re.MULTILINE)
    # Rows are compact CSV lines, not fixed-width columns padded to the widest cell.
    assert "city-07,1007" in content
    assert metadata["sheet_count"] == 2
    assert [sheet["rows"] for sheet in metadata["sheets"]] == [1105, 1105]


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


async def test_docx_keeps_tables_between_their_headings_and_explanatory_notes(tmp_path: Path) -> None:
    """Financial figures must remain beside their units and disclosure qualifications."""
    document = docx_lib.Document()
    document.add_heading("Revenue by geography", level=1)
    document.add_paragraph("FY2025, in USD millions")
    geography = document.add_table(rows=3, cols=2)
    for row, values in zip(
        geography.rows, [("Region", "Revenue"), ("United States", "144,546"), ("Other", "137,178")], strict=True
    ):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    document.add_paragraph("Revenue by country is not reported because it is impracticable.")
    document.add_heading("Cash flow", level=1)
    cash = document.add_table(rows=2, cols=2)
    for row, values in zip(
        cash.rows, [("FY2025", "Net cash from operations"), ("USD millions", "136,162")], strict=True
    ):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    nested_row = cash.add_row()
    nested_cell = nested_row.cells[0].merge(nested_row.cells[1])
    nested_cell.text = "Control inventory"
    controls = nested_cell.add_table(rows=2, cols=2)
    for row, values in zip(
        controls.rows,
        [("Category", "Technical Solution / Vendor"), ("IAM/Access Management", "Federation")],
        strict=True,
    ):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    nested_cell.add_paragraph("Keep these example values separate from actual customer implementation.")
    document.add_paragraph("End of cash flow disclosure.")
    path = tmp_path / "financial-disclosures.docx"
    document.save(path)
    original = path.read_bytes()

    content, _ = await read_docx(str(path))

    expected_order = [
        "## Revenue by geography",
        "FY2025, in USD millions",
        "--- Table 1 ---",
        "Region | Revenue",
        "United States | 144,546",
        "Other | 137,178",
        "Revenue by country is not reported because it is impracticable.",
        "## Cash flow",
        "--- Table 2 ---",
        "FY2025 | Net cash from operations",
        "USD millions | 136,162",
        "Row 3, columns 1-2:",
        "Control inventory",
        "--- Table 3 ---",
        "Category | Technical Solution / Vendor",
        "IAM/Access Management | Federation",
        "Keep these example values separate from actual customer implementation.",
        "End of cash flow disclosure.",
    ]
    positions = [content.index(text) for text in expected_order]
    assert positions == sorted(positions)
    assert content.count("IAM/Access Management | Federation") == 1
    assert path.read_bytes() == original


async def test_docx_content_controls_keep_selected_blocks_and_exclude_unselected_properties(tmp_path: Path) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    document = docx_lib.Document()
    document.add_paragraph("Before controls")
    control = OxmlElement("w:sdt")
    properties = OxmlElement("w:sdtPr")
    choices = OxmlElement("w:dropDownList")
    unselected = OxmlElement("w:listItem")
    unselected.set(qn("w:displayText"), "Unused proposed classification")
    unselected.set(qn("w:value"), "Unselected internal value")
    choices.append(unselected)
    properties.append(choices)
    control.append(properties)
    selected = OxmlElement("w:sdtContent")
    inner_control = OxmlElement("w:sdt")
    inner_selected = OxmlElement("w:sdtContent")
    inner_selected.append(document.add_paragraph("Approved scope")._p)
    inner_control.append(inner_selected)
    selected.append(inner_control)
    table = document.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [("Service", "Owner"), ("Cloud service", "Security team")], strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    selected.append(table._tbl)
    control.append(selected)
    document.element.body.insert_element_before(control, "w:sectPr")
    document.add_paragraph("After controls")
    path = tmp_path / "selected-controls.docx"
    document.save(path)
    original = path.read_bytes()

    content, _ = await read_docx(str(path))

    expected = [
        "Before controls",
        "Approved scope",
        "Service | Owner",
        "Cloud service | Security team",
        "After controls",
    ]
    positions = [content.index(text) for text in expected]
    assert positions == sorted(positions)
    assert "Unused proposed classification" not in content
    assert "Unselected internal value" not in content
    assert path.read_bytes() == original


def test_indexing_errors_stay_per_kb_during_system_kb_reindex() -> None:
    """A corrupt source now raises IndexingError; the reindex loop must report it per KB, not abort the sync."""
    from agentflow_core.knowledge.system_kbs import _best_effort_reindex_exception_types

    assert issubclass(IndexingError, _best_effort_reindex_exception_types())


@pytest.mark.parametrize("fail_on_extraction_error", [False, True])
@pytest.mark.parametrize("failure_kind", ["unreadable", "unavailable"])
async def test_managed_extraction_failure_policy_preserves_partial_ingestion(
    tmp_path: Path, fail_on_extraction_error: bool, failure_kind: str
) -> None:
    good = tmp_path / "good.txt"
    good.write_text("Supplier incidents require escalation within four hours.")
    bad = tmp_path / "bad.txt"
    if failure_kind == "unreadable":
        bad.write_bytes(b"\xff")
    failure_message = (
        "The file could not be read. Upload a valid copy."
        if failure_kind == "unreadable"
        else "The source file is unavailable. Retry processing."
    )
    later = tmp_path / "later.txt"
    later.write_bytes(b"\xff")
    paths = [good, bad, later]
    source = FileKnowledgeSource(
        paths=[str(path) for path in paths],
        file_sources={
            str(path): SourceFileInput(document_id=path.stem, object_key=path.name, source_file=path.name)
            for path in paths
        },
        chunking_overrides=_chunking_overrides(),
        **({"fail_on_extraction_error": True} if fail_on_extraction_error else {}),
    )
    if fail_on_extraction_error:
        with pytest.raises(IndexingError, match="bad.txt"):
            _ = [document async for document in source.load()]
        assert source.extraction_errors == {"bad.txt": failure_message}
    else:
        documents = [document async for document in source.load()]
        assert [document.content for document in documents] == [good.read_text()]
        assert source.extraction_errors == {
            "bad.txt": failure_message,
            "later.txt": "The file could not be read. Upload a valid copy.",
        }


async def test_corrupt_excel_file_fails_the_load_and_names_the_file(tmp_path: Path) -> None:
    import pandas as pd

    good_path = tmp_path / "good.xlsx"
    pd.DataFrame({"a": [1, 2]}).to_excel(good_path, index=False)
    bad_path = tmp_path / "bad.xlsx"
    bad_path.write_bytes(b"this is not a spreadsheet")

    source = FileKnowledgeSource(paths=[str(good_path), str(bad_path)], chunking_overrides=_chunking_overrides())

    with pytest.raises(IndexingError, match="bad.xlsx"):
        _ = [document async for document in source.load()]


async def test_excel_chunk_metadata_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    xlsx_path = tmp_path / "metrics.xlsx"
    _write_metrics_xlsx(xlsx_path)

    source = FileKnowledgeSource(paths=[str(xlsx_path)], chunking_overrides=_chunking_overrides())

    async def chunk(self, content: str, metadata: dict, document_metadata):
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


@pytest.mark.parametrize("style_kind", ["missing", "unnamed"])
async def test_docx_metadata_keeps_core_properties_when_body_style_has_no_name(tmp_path: Path, style_kind: str) -> None:
    from docx.enum.style import WD_STYLE_TYPE
    from docx.oxml.ns import qn

    from agentflow_core.knowledge.metadata_extractor import MetadataExtractor

    document = docx_lib.Document()
    document.core_properties.title = "Authored title"
    document.core_properties.author = "Document owner"
    paragraph = document.add_paragraph("Unstyled body")
    if style_kind == "missing":
        document.styles["Normal"]._element.attrib.pop(qn("w:default"))
    else:
        style = document.styles.add_style("Body without a name", WD_STYLE_TYPE.PARAGRAPH)
        paragraph.style = style
        style._element.remove(style._element.find(qn("w:name")))
    path = tmp_path / f"{style_kind}.docx"
    document.save(path)

    metadata = await MetadataExtractor().extract_metadata(str(path), content="Unstyled body")

    assert metadata.title == "Authored title"
    assert metadata.author == "Document owner"
    assert metadata.headers == []
    assert metadata.word_count == 2


@pytest.mark.parametrize(
    ("content", "author"),
    [
        ("---\nauthor: Analyst\n---\n# Report\nBody", "Analyst"),
        ("---\nauthor: ---literal---\n---\n# Report\nBody", "---literal---"),
        ("---\n# Report\nBody", None),
    ],
)
async def test_markdown_metadata_uses_delimiter_lines_without_mistaking_horizontal_rules_for_yaml(
    tmp_path: Path, content: str, author: str | None
) -> None:
    from agentflow_core.knowledge.metadata_extractor import MetadataExtractor

    path = tmp_path / "report.md"
    path.write_text(content)

    metadata = await MetadataExtractor().extract_metadata(str(path), content=content)

    assert metadata.author == author
    assert metadata.title == "Report"
    assert metadata.headers == ["# Report"]


@pytest.mark.parametrize("frontmatter", ["title: [unterminated", "- not a mapping", ""])
async def test_markdown_metadata_reports_malformed_frontmatter_instead_of_discarding_it(
    tmp_path: Path, frontmatter: str
) -> None:
    from agentflow_core.knowledge.metadata_extractor import MetadataExtractor

    path = tmp_path / "invalid.md"
    content = f"---\n{frontmatter}\n---\n# Report"
    path.write_text(content)

    with pytest.raises(ValueError, match="frontmatter"):
        await MetadataExtractor().extract_metadata(str(path), content=content)
