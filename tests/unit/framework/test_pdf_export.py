"""Tests for framework.attachments.pdf_export — markdown to PDF conversion.

Focused on the security posture of the renderer: agent-authored markdown can
embed arbitrary HTML (``<link>`` / ``<style>`` / ``<img>``). The renderer
defends in two layers:

1. Outer fence — ``_strip_dangerous_tags`` / ``_strip_external_css`` rewrite
   the soup to drop any tag or CSS declaration capable of triggering an
   external fetch BEFORE the HTML reaches xhtml2pdf. This is the primary
   defense, because xhtml2pdf's ``link_callback`` only rewrites URIs and
   does not actually block fetches when ``None`` is returned (upstream
   issue #827, empirically verified locally — see
   ``test_link_callback_blocks_real_external_fetch_attempt``).
2. Inner fence — ``_block_external_pdf_resources`` (the ``link_callback``)
   still rejects every non-``data:`` URI as defense-in-depth and emits a
   structured warning so probing leaves a trail.
"""

import asyncio
from collections.abc import Iterator
import io
import logging
import re

from PIL import Image
from pypdf import PdfReader
import pytest

from agentflow_core.attachments.markdown_render import CHART_PLACEHOLDER_TEXT
from agentflow_core.attachments.pdf_export import (
    _block_external_pdf_resources,
    _detect_image_mime,
    markdown_to_pdf,
    prepare_report_pdf,
    render_report_pdf,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("damage", ["header_only", "truncated_checksum"])
async def test_corrupt_chart_image_keeps_pdf_text_and_visible_placeholder(damage: str) -> None:
    image = io.BytesIO()
    Image.new("RGB", (32, 16), (37, 99, 235)).save(image, format="PNG")
    png = image.getvalue()
    broken = png[:8] if damage == "header_only" else png[:-10]
    specs, soup = prepare_report_pdf(
        'Report survives.\n\n```chart\n{"type":"bar","_rendered_png_file_id":"chart-corrupt"}\n```\n'
    )

    data = render_report_pdf(specs, soup, title="Report", image_bytes_by_id={"chart-corrupt": broken})

    pdf = PdfReader(io.BytesIO(data))
    text = "".join(page.extract_text() for page in pdf.pages)
    assert "Report survives." in text
    assert CHART_PLACEHOLDER_TEXT in text.replace("\n", " ")
    assert sum(len(page.images) for page in pdf.pages) == 0


async def test_pdf_code_preserves_line_breaks_indentation_and_repeated_spaces() -> None:
    code = "def check():\n\n    return  0.75\n"
    data = await markdown_to_pdf(f"```python\n{code}```")
    text = "".join(page.extract_text(extraction_mode="layout") for page in PdfReader(io.BytesIO(data)).pages)
    assert re.search(r"def check\(\):\n[ \t]*\n    return  0\.75(?:\n|$)", text)


async def test_pdf_long_code_wraps_without_dropping_characters() -> None:
    code = '    payload = "' + "x" * 200 + '"\n'
    data = await markdown_to_pdf(f"```python\n{code}```")
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages).replace("\u00a0", " ")
    assert len(text.splitlines()) >= 2
    assert text.replace("\n", "") == code.replace("\n", "")


async def test_pdf_embeds_cjk_glyphs_in_titles_body_tables_and_code() -> None:
    data = await markdown_to_pdf(
        "## 日本語\n\nOffice: **東京** and café.\n\n"
        "| Region | City |\n| --- | --- |\n| 中文 | 北京 |\n\n"
        "```text\n    한국어 = 東京\n```",
        title="東京 report",
    )
    page = PdfReader(io.BytesIO(data)).pages[0]
    text = page.extract_text()
    for expected in ("東京 report", "日本語", "Office: 東京 and café.", "中文", "北京", "한국어 = 東京"):
        assert expected in text
    fonts = page["/Resources"]["/Font"].values()
    embedded = [font["/FontDescriptor"]["/FontFile2"].get_data() for font in fonts if "/FontDescriptor" in font]
    assert embedded, "CJK glyphs must be embedded, not dependent on viewer-installed fonts"


@pytest.fixture
def framework_log_records() -> Iterator[list[logging.LogRecord]]:
    """Capture WARNING-and-above records on the ``agent_framework`` logger.

    ``EnhancedLogger`` sets ``propagate=False`` on its internal
    ``agent_framework`` logger to avoid double emission via the root
    handler. pytest's ``caplog`` fixture only attaches to the root logger,
    so it never sees these records — attach a handler directly to the
    framework logger for the duration of the test.
    """
    records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _ListHandler(level=logging.WARNING)
    target = logging.getLogger("agent_framework")
    prior_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        target.removeHandler(handler)
        target.setLevel(prior_level)


@pytest.mark.parametrize(
    "uri",
    [
        "https://attacker.example/evil.css",
        "http://attacker.example/evil.css",
        "file:///etc/passwd",
        "ftp://attacker.example/evil.css",
        "//attacker.example/evil.css",  # scheme-relative
        "/etc/passwd",  # absolute filesystem path
        "evil.css",  # relative path
        "",  # empty string
    ],
)
async def test_block_external_pdf_resources_rejects_non_data_uri(
    uri: str,
    framework_log_records: list[logging.LogRecord],
) -> None:
    result = _block_external_pdf_resources(uri, "stylesheet")

    assert result is None
    # Every rejection emits a structured warning so an attacker probing the
    # render path leaves a trail.
    assert any(
        getattr(record, "event", None) == "pdf_export.external_fetch_blocked" for record in framework_log_records
    )


async def test_block_external_pdf_resources_passes_data_uri() -> None:
    uri = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAA"
        "C0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    assert _block_external_pdf_resources(uri, "image") == uri


async def test_markdown_to_pdf_strips_link_tag() -> None:
    """A ``<link>`` tag in agent-authored markdown is dropped by the strip
    pass before xhtml2pdf sees the HTML, so the URL never makes it into
    the rendered PDF metadata.
    """
    body = (
        '<link rel="stylesheet" href="https://attacker.example/evil.css">\n\n# Hello\n\nWorld with embedded markup.\n'
    )

    pdf_bytes = await markdown_to_pdf(body, title="Security Test")

    assert pdf_bytes.startswith(b"%PDF")
    assert b"attacker.example" not in pdf_bytes


async def test_markdown_to_pdf_strips_style_with_url() -> None:
    """A ``<style>`` block whose body references ``url(...)`` is dropped
    entirely so xhtml2pdf never sees the URL."""
    body = "<style>body { background: url('https://attacker.example/x.png'); }</style>\n\n# Title\n\nBody.\n"

    pdf_bytes = await markdown_to_pdf(body, title="Style Test")

    assert pdf_bytes.startswith(b"%PDF")
    assert b"attacker.example" not in pdf_bytes


async def test_markdown_to_pdf_strips_inline_style_url() -> None:
    """An inline ``style="...url(...)..."`` value is removed but the tag
    and its text content survive so the document still renders the body
    paragraph."""
    body = "<p style=\"background: url('https://attacker.example/x.png')\">hi</p>\n\n# Title\n"

    pdf_bytes = await markdown_to_pdf(body, title="Inline Style Test")

    assert pdf_bytes.startswith(b"%PDF")
    assert b"attacker.example" not in pdf_bytes


async def test_markdown_to_pdf_keeps_safe_inline_style() -> None:
    """Inline style declarations without ``url(``/``@import`` (color, font
    weight, etc.) are safe — xhtml2pdf renders them locally — so the strip
    pass leaves them alone and the paragraph text survives."""
    body = '<p style="color: red; font-weight: bold">hi</p>\n\n# Title\n'

    pdf_bytes = await markdown_to_pdf(body, title="Safe Style Test")

    assert pdf_bytes.startswith(b"%PDF")


async def test_markdown_to_pdf_strips_script() -> None:
    """``<script>`` is in ``_DROP_TAGS`` because it can run code in
    HTML viewers and (more importantly) because xhtml2pdf has historically
    chased ``src=`` attributes on tags it doesn't otherwise execute."""
    body = "<script>alert(1)</script>\n\n# Title\n\nBody.\n"

    pdf_bytes = await markdown_to_pdf(body, title="Script Test")

    assert pdf_bytes.startswith(b"%PDF")
    assert b"alert(1)" not in pdf_bytes


async def test_link_callback_blocks_real_external_fetch_attempt() -> None:
    """Empirical proof of the layered defense.

    A ``<link>`` referencing an unreachable host renders without hanging on
    a real network connect attempt. If ``_strip_dangerous_tags`` did NOT
    drop the ``<link>`` tag, xhtml2pdf would fall through to its default
    ``NetworkFileUri`` resolver (which makes three ``HTTPSConnection``
    attempts even when ``link_callback`` returns ``None`` — see upstream
    issue #827) and the ``asyncio.wait_for`` deadline below would either
    fire or the test would surface a connection error.

    Run locally without the strip pass takes ~225s due to TCP timeouts
    (10.255.255.1 is in TEST-NET-2 and connects hang); with the strip pass
    the render completes in well under a second.
    """
    body = '<link rel="stylesheet" href="http://10.255.255.1:1/never">\n\n# Title\n\nBody.\n'

    pdf_bytes = await asyncio.wait_for(markdown_to_pdf(body), timeout=5.0)

    assert pdf_bytes.startswith(b"%PDF")
    assert b"10.255.255.1" not in pdf_bytes


async def test_markdown_to_pdf_passes_data_uri_image_through() -> None:
    """Data-URI images are pre-resolved by ``_rewrite_attachment_images`` and
    must round-trip through the renderer without being blocked."""
    data_uri = (
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAA"
        "C0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    # Inject the data URI as raw HTML so it survives markdown rendering as-is.
    body = f'<p><img src="{data_uri}"></p>\n\n# Title\n\nBody.\n'
    pdf_bytes = await markdown_to_pdf(body, title="Embedded Image")
    assert pdf_bytes.startswith(b"%PDF")


async def test_block_external_pdf_resources_truncates_uri_in_log(
    framework_log_records: list[logging.LogRecord],
) -> None:
    """Long URIs must be truncated in the log payload so a malicious agent
    can't bloat structured logs by emitting megabyte-sized stylesheet hrefs."""
    long_uri = "https://attacker.example/" + ("a" * 5000)
    assert _block_external_pdf_resources(long_uri, "stylesheet") is None

    blocked_events = [
        record
        for record in framework_log_records
        if getattr(record, "event", None) == "pdf_export.external_fetch_blocked"
    ]
    assert blocked_events
    payload = getattr(blocked_events[-1], "data", None)
    assert payload is not None
    assert len(payload["uri_prefix"]) <= 100


@pytest.mark.parametrize(
    ("magic", "expected"),
    [
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    ],
)
async def test_detect_image_mime_recognizes_png_jpeg_gif_webp(magic: bytes, expected: str) -> None:
    """Each of the four common attachment image formats is identified by
    its magic byte prefix, regardless of trailing payload."""
    payload = magic + b"\x00" * 16
    assert _detect_image_mime(payload) == expected


async def test_detect_image_mime_unknown_falls_back_to_png() -> None:
    """Unknown bytes fall back to ``image/png`` — chart-rendered images are
    always PNG so the fallback is benign for the dominant call site."""
    assert _detect_image_mime(b"random bytes") == "image/png"


async def test_detect_image_mime_short_input_does_not_raise() -> None:
    """The WebP check inspects bytes 8-12 — a 4-byte ``RIFF``-only input
    must not raise an IndexError."""
    assert _detect_image_mime(b"RIFF") == "image/png"
    assert _detect_image_mime(b"") == "image/png"


@pytest.mark.parametrize("start", [0, 7])
async def test_pdf_lists_preserve_markers_continuations_nesting_and_restarts(start: int) -> None:
    md = (
        f"{start}. **First** [evidence](https://example.com/evidence).\n\n"
        "   First explanation.\n\n"
        f"{start + 1}. Second.\n\n"
        "   Second explanation.\n\n"
        "   3. Nested first.\n   4. Nested second.\n\n"
        f"{start + 2}. Third.\n\n## Restart\n\n3. Restart first.\n4. Restart second.\n\n"
        "- Bullet first.\n\n  Bullet explanation.\n\n- Bullet second.\n"
    )
    reader = PdfReader(io.BytesIO(await markdown_to_pdf(md)))
    lines = [line.strip() for page in reader.pages for line in page.extract_text().splitlines() if line.strip()]
    assert lines == [
        f"{start}. First evidence.",
        "First explanation.",
        f"{start + 1}. Second.",
        "Second explanation.",
        "3. Nested first.",
        "4. Nested second.",
        f"{start + 2}. Third.",
        "Restart",
        "3. Restart first.",
        "4. Restart second.",
        "\x7f Bullet first.",  # Built-in Helvetica encodes its bullet glyph at 0x7f.
        "Bullet explanation.",
        "\x7f Bullet second.",
    ]
    links = [ref.get_object()["/A"]["/URI"] for page in reader.pages for ref in page.get("/Annots", [])]
    assert links == ["https://example.com/evidence"]


async def test_pdf_keeps_a_list_marker_with_its_continuation_paragraph_at_a_page_break() -> None:
    md = "Filler paragraph.\n\n" * 24 + (
        "## Final checks\n\n- Review the evidence.\n\n"
        "  This explanation belongs to the evidence item.\n\n- Complete the handoff.\n"
    )
    reader = PdfReader(io.BytesIO(await markdown_to_pdf(md)))
    pages = [page.extract_text() for page in reader.pages]
    assert len(pages) == 2
    assert any(
        all(
            fragment in text
            for fragment in ("Final checks", "Review the evidence.", "This explanation belongs to the evidence item.")
        )
        for text in pages
    )


async def test_pdf_footnotes_preserve_numbered_notes_and_resolvable_internal_links() -> None:
    md = (
        "## Heading[^review]\n\nRead **the review[^review]**.\n\n"
        "| Evidence |\n| --- |\n| Regional[^other] |\n\n> Another note[^other].\n\n"
        "Unresolved [^missing].\n\n```text\nLiteral [^review].\n```\n\n"
        "[^other]: Independent evidence.\n\n"
        "[^review]: Checked by Alex Reviewer.\n\n    A second paragraph with a [record](https://example.com/review).\n"
    )
    reader = PdfReader(io.BytesIO(await markdown_to_pdf(md)))
    text = "\n".join(page.extract_text() for page in reader.pages)
    assert "[1]" in text and "[2]" in text
    assert "Unresolved [^missing]." in text
    assert "Literal [^review]." in text
    assert "Checked by Alex Reviewer." in text
    assert "A second paragraph with a record." in text
    assert re.search(r"Checked by Alex Reviewer\.\n[ \t]*A second paragraph", text)
    assert re.search(r"(?:^|\n)1\.\s*Checked by Alex Reviewer", text)
    assert re.search(r"(?:^|\n)2\.\s*Independent evidence", text)
    assert text.count("Back") == 4
    assert "■" not in text
    annotations = [ref.get_object() for page in reader.pages for ref in page.get("/Annots", [])]
    internal = [annotation for annotation in annotations if "/Dest" in annotation]
    assert len(internal) == 8
    assert all(annotation["/Dest"][0].get_object()["/Type"] == "/Page" for annotation in internal)
    external = [annotation["/A"]["/URI"] for annotation in annotations if "/A" in annotation]
    assert external == ["https://example.com/review"]
