"""Unit tests for the new attachment parsers (HTML, Markdown).

Markdown reuses ``TextParser`` directly; the round-trip just verifies the
registry routes ``.md`` to it. The HTML parser is a fresh implementation —
exercise tag stripping, title extraction, and the script/style scrub.
"""

from __future__ import annotations

from collections.abc import Iterator
import csv
import io
import itertools
from pathlib import Path

import pandas as pd
from pypdf import PdfWriter
import pytest
from reportlab.pdfgen import canvas

from framework.attachments.parsers import (
    MAX_PREVIEW_BYTES,
    MAX_PREVIEW_CELL_CHARS,
    MAX_PREVIEW_COLUMNS,
    MAX_PREVIEW_ROWS,
    MAX_TEXT_LENGTH,
    AttachmentParseError,
    CSVParser,
    DocxParser,
    ExcelParser,
    HTMLParser,
    JSONParser,
    PDFParser,
    TextParser,
    _last_csv_record_end,
    get_parser,
)
from framework.models.enums import FileType

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_LEGACY_XLS_FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "attachments" / "legacy_workbook.xls"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "src"),
    [
        (".md", "# Heading\n\nSome **bold** body text."),
        (".vtt", "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\nCafé, Québec & 東京\n"),
    ],
)
async def test_text_attachment_parser_preserves_authored_text_and_caption_cues(tmp_path, extension, src) -> None:
    path = tmp_path / f"source{extension}"
    path.write_text(src, encoding="utf-8")
    result = await get_parser(str(path)).parse(str(path))
    assert result["text"] == src
    assert result["summary"] == f"Text file with {len(src.split()):,} words"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "kind"),
    [(".mp4", "video"), (".webm", "video"), (".mp3", "audio"), (".wav", "audio"), (".ogg", "audio"), (".m4a", "audio")],
)
async def test_playable_attachments_produce_metadata_without_reading_binary_as_a_transcript(
    tmp_path, extension, kind
) -> None:
    path = tmp_path / f"review{extension}"
    path.write_bytes(b"\x00\xff\x80binary media")
    parser = get_parser(str(path))
    expected = f"{kind.capitalize()} file: {path.name}. Stored for playback; no transcript has been extracted."
    for result in [await parser.parse(str(path)), await parser.parse_full(str(path))]:
        assert result == {
            "text": expected,
            "summary": expected,
            "structured": {"media_type": kind, "transcript_available": False},
        }
    assert path.read_bytes() == b"\x00\xff\x80binary media"


@pytest.mark.asyncio
async def test_full_text_parser_path_preserves_content_beyond_prompt_preview(tmp_path) -> None:
    src = ("a" * (MAX_TEXT_LENGTH + 10)) + " retrieval tail"
    text_path = tmp_path / "large.txt"
    text_path.write_text(src, encoding="utf-8")

    result = await TextParser().parse_full(str(text_path))

    assert result["text"].endswith("retrieval tail")
    assert len(result["text"]) == len(src)


@pytest.mark.asyncio
async def test_preview_parser_marks_content_truncated(tmp_path) -> None:
    text_path = tmp_path / "large.txt"
    text_path.write_text("x" * (MAX_TEXT_LENGTH + 1), encoding="utf-8")

    result = await TextParser().parse(str(text_path))

    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_docx_preview_marks_content_truncated_before_the_preview_is_cut(tmp_path) -> None:
    from docx import Document

    doc = Document()
    doc.add_paragraph("x" * (MAX_TEXT_LENGTH + 1))
    docx_path = tmp_path / "large.docx"
    doc.save(docx_path)

    result = await DocxParser().parse(str(docx_path))

    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_html_parser_strips_scripts_and_styles(tmp_path) -> None:
    src = (
        "<html><head><title>Sample</title>"
        "<style>body { color: red; }</style>"
        "<script>alert('xss')</script></head>"
        "<body><p>Hello <strong>world</strong>.</p></body></html>"
    )
    html_path = tmp_path / "doc.html"
    html_path.write_text(src, encoding="utf-8")

    parser = get_parser(str(html_path))
    result = await parser.parse(str(html_path))

    assert "alert" not in result["text"]
    assert "color: red" not in result["text"]
    assert "Hello" in result["text"]
    assert "world" in result["text"]


@pytest.mark.asyncio
async def test_html_preview_marks_truncated_source_even_when_removed_markup_has_no_text(tmp_path) -> None:
    html_path = tmp_path / "large.html"
    html_path.write_text(
        f"<html><body>visible<script>{'x' * (MAX_TEXT_LENGTH + 1)}</script></body></html>",
        encoding="utf-8",
    )

    result = await HTMLParser().parse(str(html_path))

    assert result["text"] == "visible"
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "html_input,expected_title",
    [
        ("<title>Plain text</title>", "Plain text"),
        ("<title>Hello <b>World</b></title>", "Hello World"),
        ("<title>  Multi    spaces </title>", "Multi spaces"),
        ("<title></title>", None),
        ("<html><body>No title</body></html>", None),
    ],
)
async def test_html_parser_title_extraction(tmp_path, html_input, expected_title) -> None:
    """Python 3.11.15+ treats ``<title>`` as RCDATA (CPython #137836), so the
    parser re-parses the inner HTML outside the title context. Covers plain,
    nested-tag, multi-whitespace, empty, and missing-title cases — all must
    converge on the same output across Python versions."""
    html_path = tmp_path / "doc.html"
    html_path.write_text(html_input, encoding="utf-8")

    parser = HTMLParser()
    result = await parser.parse(str(html_path))

    if expected_title is None:
        assert result["structured"] is None
    else:
        assert result["structured"] == {"title": expected_title}
        assert result["summary"].endswith(f": {expected_title}")


@pytest.mark.asyncio
async def test_html_parser_title_extraction_rcdata_safe(tmp_path, monkeypatch) -> None:
    """Verify nested-title extraction works when html.parser treats ``<title>``
    as RCDATA. Python 3.11.15+ added 'title' to the RCDATA-like elements list
    (CPython #137836). This monkeypatches the stdlib parser to simulate that
    behavior on older Pythons, so the regression is caught on every interpreter
    — not just CI. Without the fix the inner ``<b>`` becomes a literal text
    node and the title comes out as ``"Hello <b>World</b>"``."""
    import html.parser

    original = html.parser.HTMLParser.CDATA_CONTENT_ELEMENTS
    monkeypatch.setattr(
        html.parser.HTMLParser,
        "CDATA_CONTENT_ELEMENTS",
        original + ("title", "textarea"),
    )

    src = "<title>Hello <b>World</b></title>"
    html_path = tmp_path / "doc.html"
    html_path.write_text(src, encoding="utf-8")

    parser = HTMLParser()
    result = await parser.parse(str(html_path))

    assert result["structured"] == {"title": "Hello World"}
    assert result["summary"].endswith(": Hello World")


@pytest.mark.asyncio
async def test_html_parser_summary_without_title(tmp_path) -> None:
    src = "<html><body><p>untitled</p></body></html>"
    html_path = tmp_path / "doc.html"
    html_path.write_text(src, encoding="utf-8")

    parser = HTMLParser()
    result = await parser.parse(str(html_path))

    assert result["summary"].startswith("HTML file (")
    assert result["summary"].endswith(" bytes)")
    assert result["structured"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parser", "filename", "content", "expected_text", "expected_worker"),
    [
        (TextParser(), "doc.txt", "plain text", "plain text", "_parse_text_file"),
        (JSONParser(), "doc.json", '{"answer": 42}', '"answer": 42', "_parse_json_file"),
        (HTMLParser(), "doc.html", "<html><body>Hello</body></html>", "Hello", "_parse_html_file"),
    ],
)
async def test_async_text_like_parsers_offload_file_parsing(
    tmp_path,
    monkeypatch,
    parser,
    filename,
    content,
    expected_text,
    expected_worker,
) -> None:
    file_path = tmp_path / filename
    file_path.write_text(content, encoding="utf-8")
    calls = []

    async def _to_thread(func, *args, **kwargs):
        calls.append((func, args, kwargs))
        return func(*args, **kwargs)

    monkeypatch.setattr("framework.attachments.parsers.asyncio.to_thread", _to_thread)

    result = await parser.parse(str(file_path))

    assert expected_text in result["text"]
    assert len(calls) == 1
    assert calls[0][0].__name__ == expected_worker
    assert calls[0][1] == (str(file_path), MAX_TEXT_LENGTH)
    assert calls[0][2] == {}


@pytest.mark.asyncio
async def test_json_parser_raises_a_parse_error_for_a_missing_file(tmp_path) -> None:
    with pytest.raises(AttachmentParseError, match="Could not read JSON file"):
        await JSONParser().parse(str(tmp_path / "missing.json"))


def _write_pdf(path: Path, pages: list[list[str]]) -> bytes:
    output = io.BytesIO()
    document = canvas.Canvas(output, pagesize=(612, 792))
    for lines in pages:
        for index, line in enumerate(lines):
            document.drawString(72, 720 - 20 * index, line)
        document.showPage()
    document.save()
    path.write_bytes(output.getvalue())
    return output.getvalue()


@pytest.mark.asyncio
async def test_pdf_parser_joins_page_text_in_page_and_line_order(tmp_path) -> None:
    path = tmp_path / "ordered.pdf"
    _write_pdf(path, [["Alpha heading", "alpha body"], [], ["Gamma heading"]])

    result = await PDFParser().parse(str(path))

    assert result["text"] == "Alpha heading\nalpha body\n\nGamma heading\n"
    assert result["structured"] == {"page_count": 3}
    assert result["summary"] == "PDF with 3 pages; page images available with view_file"


@pytest.mark.asyncio
async def test_pdf_parser_raises_a_parse_error_for_encrypted_and_corrupt_pdfs(tmp_path) -> None:
    encrypted = tmp_path / "encrypted.pdf"
    writer = PdfWriter(clone_from=io.BytesIO(_write_pdf(tmp_path / "plain.pdf", [["secret body"]])))
    writer.encrypt("owner-password")
    with encrypted.open("wb") as output:
        writer.write(output)
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\nnot a pdf body\n")

    with pytest.raises(AttachmentParseError, match="PDF is encrypted and cannot be read without a password"):
        await PDFParser().parse(str(encrypted))
    with pytest.raises(AttachmentParseError, match="Data format error"):
        await PDFParser().parse(str(corrupt))

    # A failed open releases the process-wide PDFium lock for the next document.
    assert (await PDFParser().parse(str(tmp_path / "plain.pdf")))["text"] == "secret body\n"


@pytest.mark.asyncio
async def test_xls_parser_reads_legacy_workbook() -> None:
    result = await get_parser(str(_LEGACY_XLS_FIXTURE)).parse(str(_LEGACY_XLS_FIXTURE))

    assert result["structured"] == {"sheets": ["Legacy Sales"]}
    assert "EMEA" in result["text"]
    assert "1250" in result["text"]
    assert "APAC" in result["text"]
    assert "980" in result["text"]


def test_filetype_enum_includes_legacy_excel() -> None:
    assert FileType.is_supported(".xls")
    assert ".xls" in FileType.get_supported_extensions()


# ---------------------------------------------------------------------------
# Tabular previews are bounded by bytes, not rows.
#
# ``MAX_PREVIEW_ROWS`` describes how many rows a reader should see, not how much
# work the preview may cost. A file with no row boundary is one row of whatever
# size it happens to be, so a row limit reads all of it, renders it into a
# padded table several times the original size, and hands that string to a
# CPU-bound tokenizer inside the upload request.
# ---------------------------------------------------------------------------

PIPELINE_CSV = (
    "date,account,type,amount,stage\n"
    "2026-09-19,acct-000123,Renewal,48210.55,closed-won\n"
    "2026-09-18,acct-000124,New,1200.00,open\n"
    "2026-09-17,acct-000125,Expansion,9950.25,closed-won\n"
)

# The exact preview ``CSVParser`` produced before the byte bound existed. A
# normal file must render identically, character for character — that is what
# proves the bound is a cost ceiling and not a change in what readers see.
PIPELINE_CSV_PREVIEW = (
    "CSV File: pipeline.csv\n"
    "Preview rows: 3, Columns: 5\n"
    "Schema:\n"
    "- date: str\n"
    "- account: str\n"
    "- type: str\n"
    "- amount: float64\n"
    "- stage: str\n"
    "\n"
    "Preview:\n"
    "+------------+-------------+-----------+----------+------------+\n"
    "| date       | account     | type      |   amount | stage      |\n"
    "+============+=============+===========+==========+============+\n"
    "| 2026-09-19 | acct-000123 | Renewal   | 48210.6  | closed-won |\n"
    "+------------+-------------+-----------+----------+------------+\n"
    "| 2026-09-18 | acct-000124 | New       |  1200    | open       |\n"
    "+------------+-------------+-----------+----------+------------+\n"
    "| 2026-09-17 | acct-000125 | Expansion |  9950.25 | closed-won |\n"
    "+------------+-------------+-----------+----------+------------+"
)


@pytest.mark.asyncio
async def test_csv_preview_is_byte_for_byte_unchanged_for_a_normal_file(tmp_path) -> None:
    csv_path = tmp_path / "pipeline.csv"
    csv_path.write_text(PIPELINE_CSV, encoding="utf-8")

    result = await CSVParser().parse(str(csv_path))

    assert result["text"] == PIPELINE_CSV_PREVIEW
    assert result["structured"] == {
        "schema": {"date": "str", "account": "str", "type": "str", "amount": "float64", "stage": "str"},
        "row_count": 3,
        "column_count": 5,
    }
    assert "content_preview_truncated" not in result


@pytest.mark.asyncio
async def test_csv_preview_bounds_a_file_with_no_row_boundary(tmp_path) -> None:
    """A row limit reads a row-boundary-free file whole; a byte limit does not."""
    csv_path = tmp_path / "degenerate.csv"
    csv_path.write_bytes(b"E" * (MAX_PREVIEW_BYTES * 4))

    result = await CSVParser().parse(str(csv_path))

    # Exactly the byte budget reached pandas: the whole file collapses into one
    # column whose name is the chunk that was read, so its length is the bound.
    (column_name,) = result["structured"]["schema"]
    assert len(column_name) == MAX_PREVIEW_BYTES
    assert len(result["text"]) <= MAX_PREVIEW_BYTES
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_csv_preview_still_reports_row_count_truncation(tmp_path) -> None:
    """The byte bound is added alongside the row bound, not in place of it."""
    rows = "".join(f"{index},row-{index}\n" for index in range(MAX_PREVIEW_ROWS + 5))
    csv_path = tmp_path / "many-rows.csv"
    csv_path.write_text(f"id,label\n{rows}", encoding="utf-8")

    result = await CSVParser().parse(str(csv_path))

    assert csv_path.stat().st_size < MAX_PREVIEW_BYTES  # nothing here is cut by bytes
    assert result["structured"]["row_count"] == MAX_PREVIEW_ROWS
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_csv_preview_drops_the_row_the_byte_bound_cut_in_half(tmp_path) -> None:
    """A byte cut lands mid-row; the last preview row must not be malformed."""
    row = "2026-09-19,acct-000123,Renewal,48210.55,closed-won\n"
    csv_path = tmp_path / "wide.csv"
    csv_path.write_text(
        "date,account,type,amount,stage\n" + row * ((MAX_PREVIEW_BYTES * 3) // len(row)),
        encoding="utf-8",
    )

    result = await CSVParser().parse(str(csv_path))

    # Every rendered row is complete: the partial trailing line was dropped
    # rather than parsed into a short, silently wrong final row.
    assert result["structured"]["row_count"] == MAX_PREVIEW_ROWS
    assert result["text"].count("closed-won") == MAX_PREVIEW_ROWS
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_csv_preview_cuts_at_a_record_boundary_not_a_quoted_newline(tmp_path) -> None:
    """A quoted field may contain newlines; the cut must not land inside one."""
    header = "date,note,stage\n"
    note = "\n".join(["line"] * 3000)
    record = f'2026-09-19,"{note}",closed-won\n'
    # Fewer complete records than MAX_PREVIEW_ROWS fit in the budget, so pandas
    # reads up to the cut, and the cut lands inside a quoted multiline field.
    complete_records = (MAX_PREVIEW_BYTES - len(header)) // len(record)
    cut_in_record = (MAX_PREVIEW_BYTES - len(header)) % len(record)
    assert complete_records < MAX_PREVIEW_ROWS
    assert record.index('"') < cut_in_record < record.rindex('"')
    csv_path = tmp_path / "multiline.csv"
    csv_path.write_text(header + record * (complete_records * 3), encoding="utf-8")

    result = await CSVParser().parse(str(csv_path))

    assert result["structured"]["row_count"] == complete_records
    assert result["text"].count("closed-won") == complete_records
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
async def test_csv_preview_keeps_literal_quotes_before_a_truncated_quoted_record(tmp_path, newline) -> None:
    """A quote inside an unquoted value is literal; it must not flip the quoting of every later record."""
    csv_path = tmp_path / "quoted-values.csv"
    csv_path.write_bytes(
        (f'id,note{newline}1,three"inch{newline}2,"' + (f"long{newline}" * MAX_PREVIEW_BYTES) + f'"{newline}').encode()
    )
    complete = pd.read_csv(csv_path)
    assert list(complete["id"]) == [1, 2]
    assert complete["note"].iloc[0] == 'three"inch'

    result = await CSVParser().parse(str(csv_path))

    assert result["structured"]["row_count"] == 1
    assert result["structured"]["column_count"] == 2
    assert 'three"inch' in result["text"]
    assert result["content_preview_truncated"] is True


def _bounded_csv_documents() -> Iterator[tuple[bytes, tuple[int, ...]]]:
    """Every two-record, one-column document over a small alphabet, with the offset just past each record."""
    alphabet = ("a", '"', ",", "\n", "\r", "é")
    values = ["".join(chars) for size in range(3) for chars in itertools.product(alphabet, repeat=size)]
    for newline in ("\n", "\r\n", "\r"):
        header = f"value{newline}".encode()
        rows: set[bytes] = set()
        for value in values:
            for quoting in (csv.QUOTE_MINIMAL, csv.QUOTE_ALL):
                output = io.StringIO(newline="")
                csv.writer(output, lineterminator=newline, quoting=quoting).writerow([value])
                rows.add(output.getvalue().encode())
            if value and not value.startswith('"') and not any(character in value for character in ",\r\n"):
                rows.add(f"{value}{newline}".encode())
        for first, second in itertools.product(sorted(rows), repeat=2):
            ends = (len(header), len(header + first), len(header + first + second))
            if newline == "\r\n":
                ends = tuple(sorted((*ends, *(end - 1 for end in ends))))
            yield header + first + second, ends


def test_every_byte_cut_keeps_exactly_the_complete_csv_records_before_it() -> None:
    """Whatever byte the bound lands on, the preview keeps every record that ends before it and nothing after."""
    for document, ends in _bounded_csv_documents():
        for cut in range(ends[0], len(document) + 1):
            record_end, _ = _last_csv_record_end(document[:cut])
            expected = max(end for end in ends if end <= cut)
            assert record_end is not None
            assert document[:record_end].rstrip(b"\r\n") == document[:expected].rstrip(b"\r\n"), (document, cut)


@pytest.mark.asyncio
async def test_csv_preview_closes_a_quoted_field_larger_than_the_byte_bound(tmp_path) -> None:
    """A first record larger than the budget stays one parseable, truncated row."""
    csv_path = tmp_path / "huge-cell.csv"
    csv_path.write_text('"' + "line\n" * MAX_PREVIEW_BYTES + '",id\n1,2\n', encoding="utf-8")

    result = await CSVParser().parse(str(csv_path))

    (column_name,) = result["structured"]["schema"]
    assert column_name.startswith("line\nline\n")
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_csv_preview_keeps_a_multibyte_character_whole_at_the_byte_bound(tmp_path) -> None:
    """The bound counts bytes, so it can land inside a character; it must not split one."""
    csv_path = tmp_path / "unicode.csv"
    # "é" is two bytes, so an odd-length budget always cuts one in half.
    csv_path.write_bytes("é".encode() * MAX_PREVIEW_BYTES)

    result = await CSVParser().parse(str(csv_path))

    assert result["content_preview_truncated"] is True
    assert "�" not in result["text"]


@pytest.mark.asyncio
async def test_csv_preview_caps_a_cell_too_wide_to_render(tmp_path) -> None:
    """Grid rendering pads every line to the widest cell, so width is capped too."""
    csv_path = tmp_path / "wide-cell.csv"
    csv_path.write_text(f"note,id\n{'E' * (MAX_PREVIEW_CELL_CHARS * 20)},1\n", encoding="utf-8")

    result = await CSVParser().parse(str(csv_path))

    widest_line = max(len(line) for line in result["text"].splitlines())
    assert widest_line <= MAX_PREVIEW_CELL_CHARS * 2
    # The full value stays in the stored original; only the rendering is cut.
    assert "E" * (MAX_PREVIEW_CELL_CHARS * 20) not in result["text"]


@pytest.mark.asyncio
async def test_excel_preview_bounds_a_worksheet_too_wide_to_render(tmp_path) -> None:
    """A small, highly compressible workbook must not expand without limit."""
    from openpyxl import Workbook

    cell = "E" * 32_767  # Excel's own per-cell ceiling
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Big")
    sheet.append([f"c{index}" for index in range(MAX_PREVIEW_COLUMNS * 4)])
    for _ in range(MAX_PREVIEW_ROWS + 2):
        sheet.append([cell] * (MAX_PREVIEW_COLUMNS * 4))
    xlsx_path = tmp_path / "wide.xlsx"
    workbook.save(xlsx_path)

    result = await ExcelParser().parse(str(xlsx_path))

    # Cell text in the preview window dwarfs the upload it arrived in, because
    # the sheet compresses. That ratio is the hazard; the preview must not track it.
    cell_text_in_preview_window = (MAX_PREVIEW_COLUMNS * 4) * MAX_PREVIEW_ROWS * len(cell)
    assert xlsx_path.stat().st_size < cell_text_in_preview_window // 100
    assert len(result["text"]) <= MAX_TEXT_LENGTH + len("\n[... content truncated ...]")
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_excel_preview_bounds_the_columns_it_reads(tmp_path) -> None:
    """Rows are capped; the other dimension of a worksheet is capped as well."""
    from openpyxl import Workbook

    columns = MAX_PREVIEW_COLUMNS + 7
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Wide")
    sheet.append([f"c{index}" for index in range(columns)])
    sheet.append([f"v{index}" for index in range(columns)])
    xlsx_path = tmp_path / "many-columns.xlsx"
    workbook.save(xlsx_path)

    result = await ExcelParser().parse(str(xlsx_path))

    assert f"c{MAX_PREVIEW_COLUMNS - 1}" in result["text"]
    assert f"c{MAX_PREVIEW_COLUMNS}" not in result["text"]
    assert f"[... {columns - MAX_PREVIEW_COLUMNS} more columns ...]" in result["text"]
    assert result["content_preview_truncated"] is True


@pytest.mark.asyncio
async def test_excel_preview_is_unchanged_for_a_normal_worksheet(tmp_path) -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Summary"
    sheet.append(["account", "amount"])
    sheet.append(["acct-000123", 48210.55])
    sheet.append(["acct-000124", 1200.0])
    xlsx_path = tmp_path / "summary.xlsx"
    workbook.save(xlsx_path)

    result = await ExcelParser().parse(str(xlsx_path))

    assert result["text"] == (
        "Excel File: summary.xlsx\n"
        "\n--- Sheet: Summary ---\n"
        "    account   amount\n"
        "acct-000123 48210.55\n"
        "acct-000124  1200.00"
    )
    assert result["structured"] == {"sheets": ["Summary"]}
    assert "content_preview_truncated" not in result
