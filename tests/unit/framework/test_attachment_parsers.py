"""Unit tests for the new attachment parsers (HTML, Markdown).

Markdown reuses ``TextParser`` directly; the round-trip just verifies the
registry routes ``.md`` to it. The HTML parser is a fresh implementation —
exercise tag stripping, title extraction, and the script/style scrub.
"""

from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from framework.attachments.parsers import (
    MAX_TEXT_LENGTH,
    DocxParser,
    HTMLParser,
    JSONParser,
    PDFParser,
    TextParser,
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
    assert calls[0][1] == (str(file_path),)
    assert calls[0][2] == {}


@pytest.mark.asyncio
async def test_json_parser_handles_missing_file(tmp_path) -> None:
    result = await JSONParser().parse(str(tmp_path / "missing.json"))

    assert result["summary"] == "Error reading JSON file"
    assert "No such file" in result["text"] or "cannot find" in result["text"]


@pytest.mark.asyncio
async def test_pdf_parser_closes_document_when_page_parsing_fails(monkeypatch, tmp_path) -> None:
    class _Document:
        page_count = 1

        def __init__(self) -> None:
            self.closed = False

        def close(self):
            self.closed = True

        def load_page(self, _page_number: int):
            raise RuntimeError("page parse failed")

    document = _Document()
    monkeypatch.setitem(sys.modules, "fitz", SimpleNamespace(open=lambda _path: document))

    with pytest.raises(RuntimeError, match="page parse failed"):
        await PDFParser().parse(str(tmp_path / "broken.pdf"))

    assert document.closed is True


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
