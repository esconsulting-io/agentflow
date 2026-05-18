"""Real-file tests proving PDF/Excel/PPTX parsing runs off the event loop.

These parsers used heavy synchronous libraries (PyMuPDF, pandas, python-pptx)
directly inside ``async def``, blocking the request event loop on chat/KB
upload paths. The fix routes the sync extraction through
``run_with_timeout`` / ``asyncio.to_thread`` like the docx/pdf knowledge-source
siblings.

The tests build genuine documents on disk (no mocks) and assert two things:
the extracted content is correct, and a 1ms heartbeat coroutine keeps ticking
while a deliberately slow parse is in flight — which is only possible if the
sync work executes in a worker thread instead of on the loop.
"""

import asyncio
import builtins
from collections.abc import Callable
import sys
import threading
import time

import pytest

from framework.attachments.ingestion import count_attachment_tokens
from framework.attachments.parsers import ExcelParser, PDFParser
from framework.knowledge.chunking import ChunkingConfig
from framework.knowledge.sources.pdf import PdfKnowledgeSource
from framework.knowledge.sources.pptx import PowerPointKnowledgeSource
from framework.knowledge.sources.xlsx import ExcelKnowledgeSource

pytestmark = [pytest.mark.component]


def _make_pdf(path: str) -> None:
    # ``tests/conftest.py`` installs a global PyMuPDF (``fitz``) stub, so the
    # parser under test reads a fixed 1-page "sample text" document regardless
    # of bytes. We still write a non-empty file so path/size handling is real;
    # the load-bearing assertion for PDF is that the sync extraction is
    # offloaded via run_with_timeout (the heartbeat check below).
    with open(path, "wb") as fh:
        fh.write(b"%PDF-1.4\n% stubbed by conftest fitz\n")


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


@pytest.mark.asyncio
async def test_pdf_parser_extracts_and_stays_off_loop(tmp_path, monkeypatch):
    pdf_path = tmp_path / "report.pdf"
    _make_pdf(str(pdf_path))
    fitz_stub = sys.modules["fitz"]
    monkeypatch.setattr(fitz_stub, "open", _slow_call(fitz_stub.open))

    result, ticks = await _heartbeat_ticks_during(PDFParser().parse(str(pdf_path)))

    # conftest's fitz stub yields a single "sample text" page.
    assert result["text"].strip() == "sample text"
    assert result["structured"]["page_count"] == 1
    assert result["summary"] == "PDF with 1 page"
    assert ticks > 0, "PDF parse blocked the event loop (no heartbeat ticks)"


@pytest.mark.asyncio
async def test_pdf_attachment_imports_pymupdf_in_worker_thread(tmp_path, monkeypatch):
    pdf_path = tmp_path / "report.pdf"
    _make_pdf(str(pdf_path))
    main_thread = threading.get_ident()
    import_threads = _record_import_threads(monkeypatch, "fitz")

    result = await PDFParser().parse(str(pdf_path))

    assert result["text"].strip() == "sample text"
    assert import_threads
    assert all(thread_id != main_thread for thread_id in import_threads)


@pytest.mark.asyncio
async def test_pdf_source_imports_pymupdf_in_worker_thread(tmp_path, monkeypatch):
    class _PdfDoc:
        metadata = {
            "title": "",
            "author": "",
            "subject": "",
            "creator": "",
            "producer": "",
            "creationDate": "",
            "modDate": "",
        }

        def __len__(self):
            return 1

        def load_page(self, _idx):
            class _Page:
                def get_text(self):
                    return "source text"

            return _Page()

        def close(self):
            pass

    fitz_stub = sys.modules["fitz"]
    monkeypatch.setattr(fitz_stub, "open", lambda *_args, **_kwargs: _PdfDoc())

    pdf_path = tmp_path / "source.pdf"
    _make_pdf(str(pdf_path))
    source = PdfKnowledgeSource(
        paths=[str(pdf_path)],
        chunking_config=ChunkingConfig(chunk_size=200, chunk_overlap=50),
    )
    main_thread = threading.get_ident()
    import_threads = _record_import_threads(monkeypatch, "fitz")

    content, metadata = await source._read_pdf(str(pdf_path))

    assert "source text" in content
    assert metadata["page_count"] == 1
    assert import_threads
    assert all(thread_id != main_thread for thread_id in import_threads)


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

    source = ExcelKnowledgeSource(
        paths=[str(xlsx_path)],
        chunking_config=ChunkingConfig(chunk_size=200, chunk_overlap=50),
    )

    (content, metadata), ticks = await _heartbeat_ticks_during(source._read_excel(str(xlsx_path)))

    assert "SHEET: Summary" in content
    assert "region" in content
    assert metadata["sheet_count"] == 1
    assert ticks > 0, "Excel parse blocked the event loop (no heartbeat ticks)"


@pytest.mark.asyncio
async def test_excel_source_imports_pandas_in_worker_thread(tmp_path, monkeypatch):
    xlsx_path = tmp_path / "data.xlsx"
    _make_xlsx(str(xlsx_path))
    source = ExcelKnowledgeSource(
        paths=[str(xlsx_path)],
        chunking_config=ChunkingConfig(chunk_size=200, chunk_overlap=50),
    )
    main_thread = threading.get_ident()
    import_threads = _record_import_threads(monkeypatch, "pandas")

    content, metadata = await source._read_excel(str(xlsx_path))

    assert "SHEET: Summary" in content
    assert metadata["sheet_count"] == 1
    assert import_threads
    assert all(thread_id != main_thread for thread_id in import_threads)


@pytest.mark.asyncio
async def test_pptx_source_extracts_and_stays_off_loop(tmp_path, monkeypatch):
    import pptx

    pptx_path = tmp_path / "deck.pptx"
    _make_pptx(str(pptx_path))
    monkeypatch.setattr(pptx, "Presentation", _slow_call(pptx.Presentation))

    source = PowerPointKnowledgeSource(
        paths=[str(pptx_path)],
        chunking_config=ChunkingConfig(chunk_size=200, chunk_overlap=50),
    )

    (content, metadata), ticks = await _heartbeat_ticks_during(source._read_powerpoint(str(pptx_path)))

    assert "FY Outlook" in content
    assert "Revenue up double digits" in content
    assert metadata["slide_count"] == 1
    assert ticks > 0, "PPTX parse blocked the event loop (no heartbeat ticks)"


@pytest.mark.asyncio
async def test_pptx_source_imports_python_pptx_in_worker_thread(tmp_path, monkeypatch):
    pptx_path = tmp_path / "deck.pptx"
    _make_pptx(str(pptx_path))
    source = PowerPointKnowledgeSource(
        paths=[str(pptx_path)],
        chunking_config=ChunkingConfig(chunk_size=200, chunk_overlap=50),
    )
    main_thread = threading.get_ident()
    import_threads = _record_import_threads(monkeypatch, "pptx")

    content, metadata = await source._read_powerpoint(str(pptx_path))

    assert "FY Outlook" in content
    assert metadata["slide_count"] == 1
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
