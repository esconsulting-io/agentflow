"""Real files prove parser process ownership, complete results and concurrent input isolation.

Tokenization separately gates its thread until the event loop releases it.
"""

import asyncio
import threading

from reportlab.pdfgen import canvas

from agentflow_core.attachments.ingestion import count_attachment_tokens
from agentflow_core.attachments.parsers import PDFParser
from agentflow_core.knowledge.sources.pdf import read_pdf


async def test_html_source_parses_the_complete_document_off_loop(tmp_path, monkeypatch):
    from agentflow_core.document_parsing import native_parser
    from agentflow_core.knowledge.sources import html_text

    processes = []
    spawn = native_parser.asyncio.create_subprocess_exec

    async def record_worker(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(native_parser.asyncio, "create_subprocess_exec", record_worker)
    path = tmp_path / "allocation.html"
    path.write_text(
        "<body><article><p>First allocation.</p></article><article><p>Final allocation.</p></article></body>"
    )
    content, metadata = await html_text.read_html(str(path))

    assert content == "First allocation.\n\nFinal allocation."
    assert metadata == {}
    assert len(processes) == 1
    assert processes[0].returncode == 0


def _make_pdf(path: str, text: str = "sample text") -> None:
    document = canvas.Canvas(path, pagesize=(612, 792))
    document.drawString(72, 720, text)
    document.save()


async def _parse_while_loop_releases_worker(monkeypatch, target, name, coro):
    parse = getattr(target, name)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered = asyncio.Event()
    released = threading.Event()

    def gated_parse(*args, **kwargs):
        assert threading.get_ident() != loop_thread, f"{name} blocked the event loop"
        loop.call_soon_threadsafe(entered.set)
        assert released.wait(30), f"The event loop did not release {name}"
        return parse(*args, **kwargs)

    async def release_from_loop():
        await entered.wait()
        released.set()

    monkeypatch.setattr(target, name, gated_parse)
    release_task = asyncio.create_task(release_from_loop())
    try:
        result = await coro
        assert released.is_set(), f"{name} did not run while the event loop could make progress"
        return result
    finally:
        released.set()
        release_task.cancel()
        await asyncio.gather(release_task, return_exceptions=True)


async def test_concurrent_pdf_parses_each_return_their_own_text(tmp_path):
    paths = []
    for index in range(4):
        path = tmp_path / f"concurrent-{index}.pdf"
        _make_pdf(str(path), f"document number {index}")
        paths.append(str(path))

    results = await asyncio.gather(
        *(PDFParser().parse(path) for path in paths[:2]),
        *(read_pdf(path) for path in paths[2:]),
    )

    for index, result in enumerate(results[:2]):
        assert result["text"] == f"document number {index}\n"
    for index, (content, _metadata) in enumerate(results[2:], 2):
        assert content == f"\n\n--- Page 1 ---\n\ndocument number {index}\n"


async def test_count_attachment_tokens_runs_in_thread(monkeypatch):
    from agentflow_core.attachments import ingestion as attachment_ingestion

    text = "revenue " * 100
    tokens = await _parse_while_loop_releases_worker(
        monkeypatch, attachment_ingestion, "count_local_tokens", count_attachment_tokens(text)
    )

    assert tokens > 0
