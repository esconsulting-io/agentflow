"""Real-file tests proving PDF/Excel/PPTX parsing runs off the event loop.

PDF, Excel and PowerPoint parsing (PDFium, pandas, python-pptx) is synchronous,
so it runs through ``run_with_timeout`` / ``asyncio.to_thread`` instead of
blocking the request event loop on chat/KB upload paths.

The tests use real PDF/Excel/PPTX documents. They check extracted content,
parser work occurring in worker threads, and a 1ms heartbeat advancing while a
deliberately slow parse is in flight. PDFium is not thread-safe, so concurrent
PDF parses are also exercised end to end.
"""

import asyncio
import builtins
from collections.abc import Callable
import threading
import time

import pytest
from reportlab.pdfgen import canvas

from framework.attachments.ingestion import count_attachment_tokens
from framework.attachments.parsers import ExcelParser, PDFParser
from framework.knowledge.sources.pdf import read_pdf
from framework.knowledge.sources.pptx import read_powerpoint
from framework.knowledge.sources.xlsx import read_excel
from framework.utils import pdf_pages

pytestmark = [pytest.mark.component]


@pytest.mark.asyncio
async def test_html_source_parses_the_complete_document_off_loop(tmp_path, monkeypatch):
    from framework.knowledge.sources import html_text

    path = tmp_path / "allocation.html"
    path.write_text(
        "<body><article><p>First allocation.</p></article><article><p>Final allocation.</p></article></body>"
    )
    parse = html_text.extract_html_text
    parser_threads = []

    def track_parser(*args, **kwargs):
        parser_threads.append(threading.get_ident())
        return parse(*args, **kwargs)

    monkeypatch.setattr(html_text, "extract_html_text", track_parser)
    content, _ = await html_text.read_html(str(path))

    assert content == "First allocation.\n\nFinal allocation."
    assert len(parser_threads) == 1
    assert parser_threads[0] != threading.get_ident()


def _make_pdf(path: str, text: str = "sample text") -> None:
    document = canvas.Canvas(path, pagesize=(612, 792))
    document.drawString(72, 720, text)
    document.save()


def _make_xlsx(path: str) -> None:
    import pandas as pd

    pd.DataFrame({"region": ["NA", "EMEA"], "revenue": [120, 95]}).to_excel(path, index=False, sheet_name="Summary")


def _make_pptx(path: str) -> None:
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "FY Outlook"
    slide.placeholders[1].text = "Revenue up double digits"
    prs.save(path)


def _record_import_threads(monkeypatch: pytest.MonkeyPatch, module_name: str) -> list[int]:
    """Record thread ids for imports of ``module_name`` while preserving import behavior."""
    original_import: Callable = builtins.__import__
    seen_threads: list[int] = []

    def tracking_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == module_name or name.startswith(f"{module_name}."):
            seen_threads.append(threading.get_ident())
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", tracking_import)
    return seen_threads


def _slow_call(func: Callable, *, delay: float = 0.02) -> Callable:
    """Wrap a synchronous parser dependency with a deterministic worker delay."""

    def wrapped(*args, **kwargs):
        time.sleep(delay)
        return func(*args, **kwargs)

    return wrapped


async def _heartbeat_ticks_during(coro):
    """Run ``coro`` while a 1ms heartbeat counts loop iterations.

    Returns ``(result, ticks)``. If ``coro`` blocks the event loop the
    heartbeat cannot advance and ``ticks`` stays at/near zero.
    """
    ticks = 0
    stop = False

    async def heartbeat():
        nonlocal ticks
        while not stop:
            ticks += 1
            await asyncio.sleep(0.001)

    hb = asyncio.create_task(heartbeat())
    try:
        result = await coro
    finally:
        stop = True
        await hb
    return result, ticks


def _record_pdf_open_threads(monkeypatch: pytest.MonkeyPatch, *, delay: float = 0.0) -> list[int]:
    """Record the thread of every PDF open while preserving the real parser."""
    open_pdf = pdf_pages.open_pdf
    seen_threads: list[int] = []

    def tracking_open(source):
        seen_threads.append(threading.get_ident())
        time.sleep(delay)
        return open_pdf(source)

    monkeypatch.setattr(pdf_pages, "open_pdf", tracking_open)
    return seen_threads


@pytest.mark.asyncio
async def test_pdf_parser_extracts_and_stays_off_loop(tmp_path, monkeypatch):
    pdf_path = tmp_path / "report.pdf"
    _make_pdf(str(pdf_path))
    main_thread = threading.get_ident()
    open_threads = _record_pdf_open_threads(monkeypatch, delay=0.02)

    result, ticks = await _heartbeat_ticks_during(PDFParser().parse(str(pdf_path)))

    assert result["text"] == "sample text\n"
    assert result["structured"]["page_count"] == 1
    assert result["summary"] == "PDF with 1 page; page images available with view_file"
    assert ticks > 0, "PDF parse blocked the event loop (no heartbeat ticks)"

    assert open_threads
    assert all(thread_id != main_thread for thread_id in open_threads)


@pytest.mark.asyncio
async def test_pdf_source_parses_in_worker_thread(tmp_path, monkeypatch):
    pdf_path = tmp_path / "source.pdf"
    _make_pdf(str(pdf_path), "source text")
    main_thread = threading.get_ident()
    open_threads = _record_pdf_open_threads(monkeypatch)

    content, metadata = await read_pdf(str(pdf_path))

    assert content == "\n\n--- Page 1 ---\n\nsource text\n"
    assert metadata["page_count"] == 1
    assert open_threads
    assert all(thread_id != main_thread for thread_id in open_threads)


@pytest.mark.asyncio
async def test_concurrent_pdf_parses_each_return_their_own_text(tmp_path):
    paths = []
    for index in range(12):
        path = tmp_path / f"concurrent-{index}.pdf"
        _make_pdf(str(path), f"document number {index}")
        paths.append(str(path))

    results = await asyncio.gather(
        *(PDFParser().parse(path) for path in paths[:6]),
        *(read_pdf(path) for path in paths[6:]),
    )

    for index, result in enumerate(results[:6]):
        assert result["text"] == f"document number {index}\n"
    for index, (content, _metadata) in enumerate(results[6:], 6):
        assert content == f"\n\n--- Page 1 ---\n\ndocument number {index}\n"


@pytest.mark.asyncio
async def test_excel_attachment_imports_pandas_in_worker_thread(tmp_path, monkeypatch):
    xlsx_path = tmp_path / "attachment.xlsx"
    _make_xlsx(str(xlsx_path))
    main_thread = threading.get_ident()
    import_threads = _record_import_threads(monkeypatch, "pandas")

    result = await ExcelParser().parse(str(xlsx_path))

    assert "Excel File: attachment.xlsx" in result["text"]
    assert result["structured"]["sheets"] == ["Summary"]
    assert import_threads
    assert all(thread_id != main_thread for thread_id in import_threads)


@pytest.mark.asyncio
async def test_excel_source_extracts_and_stays_off_loop(tmp_path, monkeypatch):
    import pandas as pd

    xlsx_path = tmp_path / "data.xlsx"
    _make_xlsx(str(xlsx_path))
    monkeypatch.setattr(pd, "read_excel", _slow_call(pd.read_excel))

    main_thread = threading.get_ident()
    import_threads = _record_import_threads(monkeypatch, "pandas")

    (content, metadata), ticks = await _heartbeat_ticks_during(read_excel(str(xlsx_path)))

    assert "SHEET: Summary" in content
    assert "region" in content
    assert metadata["sheet_count"] == 1
    assert ticks > 0, "Excel parse blocked the event loop (no heartbeat ticks)"

    assert import_threads
    assert all(thread_id != main_thread for thread_id in import_threads)


@pytest.mark.asyncio
async def test_pptx_source_extracts_and_stays_off_loop(tmp_path, monkeypatch):
    import pptx

    pptx_path = tmp_path / "deck.pptx"
    _make_pptx(str(pptx_path))
    monkeypatch.setattr(pptx, "Presentation", _slow_call(pptx.Presentation))

    main_thread = threading.get_ident()
    import_threads = _record_import_threads(monkeypatch, "pptx")

    (content, metadata), ticks = await _heartbeat_ticks_during(read_powerpoint(str(pptx_path)))

    assert "FY Outlook" in content
    assert "Revenue up double digits" in content
    assert metadata["slide_count"] == 1
    assert ticks > 0, "PPTX parse blocked the event loop (no heartbeat ticks)"

    assert import_threads
    assert all(thread_id != main_thread for thread_id in import_threads)


@pytest.mark.asyncio
async def test_count_attachment_tokens_runs_in_thread(tmp_path, monkeypatch):
    from framework.attachments import ingestion as attachment_ingestion

    text = "revenue " * 100
    monkeypatch.setattr(
        attachment_ingestion.litellm, "token_counter", _slow_call(attachment_ingestion.litellm.token_counter)
    )

    async def _run():
        start = time.monotonic()
        tokens = await count_attachment_tokens(text)
        return tokens, time.monotonic() - start

    (tokens, _elapsed), ticks = await _heartbeat_ticks_during(_run())

    assert tokens > 0
    assert ticks > 0, "Token counting blocked the event loop (no heartbeat ticks)"
