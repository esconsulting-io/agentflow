"""PDF exports retain authored pages and cannot fetch local or private resources."""

import asyncio
import base64
from contextlib import closing
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pypdf import PdfReader
import pytest

from agentflow_core.attachments.html_pdf_export import html_to_pdf
from agentflow_core.exceptions import ToolError
from agentflow_core.utils import pdf_pages


@pytest.fixture
def native_runner():
    with asyncio.Runner() as runner:
        yield runner


@pytest.mark.asyncio
async def test_print_layout_survives_the_native_worker() -> None:
    svg = base64.b64encode(
        b'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40">'
        b'<rect width="40" height="40" fill="#CCF664"/></svg>'
    ).decode()
    html = f"""<!doctype html><style>
        @page {{ size: 16in 9in; margin: 0 }}
        body {{ margin: 0; color: #0E251B; background: #F7F3EA }}
        section {{ box-sizing: border-box; height: 9in; padding: .5in; break-after: page }}
        section:last-child {{ break-after: auto }}
        .columns {{ display: grid; grid-template-columns: 1fr 1fr }}
        </style><section><img src="data:image/svg+xml;base64,{svg}">
        <h1>Meeting review</h1><div class="columns"><p>Recap</p><p>Decisions</p></div></section>
        <section><h1>Follow-up checklist</h1><p>Owner: Alex. Due: Friday.</p></section>
        <script>document.body.innerHTML = 'SCRIPT EXECUTED'</script>"""
    pdf = await html_to_pdf(html)
    with pdf_pages.open_pdf(pdf) as document:
        assert len(document) == 2
        assert [page.get_size() for page in document] == [(1152.0, 648.0)] * 2
        assert "Meeting review" in pdf_pages.page_text(document[0])
        assert "Recap" in pdf_pages.page_text(document[0])
        assert "Decisions" in pdf_pages.page_text(document[0])
        assert "Owner: Alex. Due: Friday." in pdf_pages.page_text(document[1])
        assert "SCRIPT EXECUTED" not in "".join(pdf_pages.page_text(page) for page in document)


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["file:///etc/passwd", "https://127.0.0.1/image.png", "http://example.com/a.png"])
async def test_unsafe_resources_fail_the_export(resource: str) -> None:
    with pytest.raises(ToolError, match="PDF export failed"):
        await html_to_pdf(f'<h1>Private</h1><img src="{resource}">')


@pytest.mark.asyncio
@pytest.mark.parametrize("html", ["", " " * 10, "x" * (2 * 1024 * 1024 + 1)], ids=["empty", "blank", "oversized"])
async def test_invalid_input_fails_before_starting_a_worker(html: str) -> None:
    with pytest.raises(ToolError, match="non-empty HTML|2 MiB"):
        await html_to_pdf(html)


@pytest.mark.asyncio
async def test_blocked_font_does_not_silently_export_a_fallback() -> None:
    html = """<style>@font-face {font-family: Secret; src: url(file:///private/font.ttf)}
        h1 {font-family: Secret}</style><h1>Review</h1>"""
    with pytest.raises(ToolError, match="PDF export failed"):
        await html_to_pdf(html)


def test_repeated_resources_share_one_bounded_fetch(monkeypatch: pytest.MonkeyPatch, native_runner) -> None:
    from agentflow_core.document_parsing import html_pdf

    calls = []

    async def fetch(_session, url, **_limits):
        calls.append(url)
        return SimpleNamespace(status=200, url=url, body=b"asset", headers={"Content-Type": "text/plain"})

    monkeypatch.setattr(
        html_pdf, "create_public_resource_session", AsyncMock(return_value=SimpleNamespace(close=AsyncMock()))
    )
    monkeypatch.setattr(html_pdf, "fetch_text_with_safe_redirects", fetch)
    monkeypatch.setattr(html_pdf, "MAX_PDF_RESOURCES", 2)
    fetcher = html_pdf.PdfResourceFetcher(runner=native_runner)
    for _ in range(10):
        assert fetcher.fetch("https://assets.example.com/logo").read() == b"asset"
    fetcher.fetch("https://assets.example.com/font")
    with pytest.raises(html_pdf.FatalURLFetchingError, match="resource count"):
        fetcher.fetch("https://assets.example.com/extra")
    assert calls == ["https://assets.example.com/logo", "https://assets.example.com/font"]


def test_resource_byte_budget_cannot_be_exceeded(monkeypatch: pytest.MonkeyPatch, native_runner) -> None:
    from agentflow_core.document_parsing import html_pdf

    monkeypatch.setattr(html_pdf, "MAX_PDF_TOTAL_RESOURCE_BYTES", 3)
    fetcher = html_pdf.PdfResourceFetcher(runner=native_runner)
    fetcher.fetch("data:text/plain,a")
    with pytest.raises(html_pdf.FatalURLFetchingError, match="could not be loaded safely"):
        fetcher.fetch("data:text/plain,more")
    assert fetcher.total_bytes == 1


@pytest.mark.parametrize("tag", ["a", "link"])
@pytest.mark.parametrize("relation", ["attachment", "alternate AtTaChMeNt"])
def test_pdf_cannot_embed_html_attachments(native_runner, tag: str, relation: str) -> None:
    from agentflow_core.document_parsing.html_pdf import render_html_pdf

    pdf = render_html_pdf(
        f'<h1>Review</h1><{tag} rel="{relation}" href="data:text/plain,hidden">asset</{tag}>',
        runner=native_runner,
    )
    document = PdfReader(BytesIO(pdf))
    assert document.attachments == {}
    assert all(
        annotation.get_object()["/Subtype"] != "/FileAttachment"
        for page in document.pages
        for annotation in page.get("/Annots", [])
    )
    assert "Review" in document.pages[0].extract_text()


@pytest.mark.parametrize("fails", [False, True])
def test_https_resources_share_a_pool_and_close_it_on_failure(monkeypatch, native_runner, fails: bool) -> None:
    from agentflow_core.document_parsing import html_pdf

    sessions = []

    async def fetch(session, url, **_kwargs):
        sessions.append(session)
        if fails and len(sessions) == 2:
            raise ValueError("Resource unavailable")
        return SimpleNamespace(status=200, url=url, body=b"asset", headers={"Content-Type": "text/plain"})

    monkeypatch.setattr(html_pdf, "fetch_text_with_safe_redirects", fetch)
    try:
        with closing(html_pdf.PdfResourceFetcher(runner=native_runner)) as fetcher:
            assert fetcher.fetch("https://assets.example.com/logo").read() == b"asset"
            if fails:
                with pytest.raises(html_pdf.FatalURLFetchingError):
                    fetcher.fetch("https://assets.example.com/font")
            else:
                assert fetcher.fetch("https://assets.example.com/font").read() == b"asset"
            assert sessions[0] is sessions[1]
            assert not sessions[0].closed
        assert sessions[0].closed
    finally:
        # Also release every pool if a regression starts creating one per asset.
        for session in sessions:
            native_runner.run(session.close())
