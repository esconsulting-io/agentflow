"""A stopped parser must be killed and reaped before temporary files and capacity are released."""

import asyncio
import json
from pathlib import Path
import signal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import docx
import pytest

from agentflow_core.document_parsing import native_parser

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize("stop", ["timeout", "cancellation"])
async def test_stopped_native_reader_reaps_process_and_releases_capacity(tmp_path, monkeypatch, stop):
    source = tmp_path / "ordinary.docx"
    source.write_text("ordinary fixture; native provider is replaced at the exec boundary")
    monkeypatch.setattr(native_parser.settings, "DOCUMENT_PARSER_CONCURRENCY", 1)
    monkeypatch.setattr(native_parser.settings, "DOCUMENT_PARSER_WALL_SECONDS", 1)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-parent-secret")
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path / "declared-tokenizer-cache"))
    spawn = asyncio.create_subprocess_exec
    children, result_paths, input_paths = [], [], []
    staged = []
    temporary_file = native_parser.tempfile.NamedTemporaryFile

    def record_staging(*args, **kwargs):
        owned = temporary_file(*args, **kwargs)
        staged.append(Path(owned.name))
        return owned

    monkeypatch.setattr(native_parser.tempfile, "NamedTemporaryFile", record_staging)
    started = asyncio.Event()

    async def waiting_reader(*args, **kwargs):
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert kwargs["env"]["TIKTOKEN_CACHE_DIR"] == str(tmp_path / "declared-tokenizer-cache")
        assert kwargs["env"]["PYTHON_DOTENV_DISABLED"] == "1"
        result_paths.append(Path(args[3]))
        # Ordinary blocking child: no hostile document, expansion, or native crash is constructed.
        script = "import sys,time; print('ready',flush=True); sys.stdin.buffer.read(); time.sleep(60)"
        kwargs["stdout"] = asyncio.subprocess.PIPE
        child = await spawn(sys.executable, "-c", script, **kwargs)
        children.append(child)
        assert await child.stdout.readline() == b"ready\n"
        write = child.stdin.write

        def write_owned(payload):
            input_path = Path(json.loads(payload)["path"])
            assert input_path.exists()
            input_paths.append(input_path)
            started.set()
            write(payload)

        child.stdin.write = write_owned
        return child

    monkeypatch.setattr(native_parser.asyncio, "create_subprocess_exec", waiting_reader)
    task = asyncio.create_task(
        native_parser.run_native_parser_bytes("pdf_info", source.read_bytes())
        if stop == "cancellation"
        else native_parser.read_native_document("docx", str(source))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    capacity = native_parser._CAPACITY.get()
    if stop == "cancellation":
        queued = asyncio.create_task(native_parser.run_native_binary_job("pptx_prepare", payload=source.read_bytes()))
        await asyncio.sleep(0)
        assert len(staged) == 1, "Queued parsing allocated files before admission"
        queued.cancel()
        await asyncio.gather(queued, return_exceptions=True)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if stop == "cancellation" else TimeoutError):
        await task
    assert [child.returncode for child in children] == [-signal.SIGKILL]
    assert all(not path.parent.exists() for path in result_paths)
    assert len(input_paths) == 1
    if stop == "cancellation":
        assert not input_paths[0].exists()
    else:
        assert input_paths[0] == source and source.exists()
    await asyncio.wait_for(capacity.acquire(), timeout=1)
    capacity.release()


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        (native_parser.NativeDocumentParseError("synthetic worker stopped"), "DOCUMENT_PROCESSING_FAILED"),
        (ValueError("PDF is encrypted and cannot be read without a password"), "PDF_ENCRYPTED"),
    ],
)
async def test_pdf_view_distinguishes_worker_failure_from_encryption(monkeypatch, failure, error_type):
    from agentflow_core import file_views
    from agentflow_core.exceptions import ToolError

    monkeypatch.setattr(
        file_views,
        "get_s3_service",
        lambda _tenant: SimpleNamespace(download_bytes=AsyncMock(return_value=b"ordinary fixture")),
    )
    monkeypatch.setattr(file_views, "run_native_parser_bytes", AsyncMock(side_effect=failure))
    source = file_views.ViewSource(tenant="fixture", kind="pdf", key="ordinary.pdf", original_hash=None)
    with pytest.raises(ToolError) as raised:
        await file_views.load_view(source, prepare=False)
    assert raised.value.error_type == error_type
    assert raised.value.is_retryable is False


@pytest.mark.asyncio
async def test_kb_plain_text_is_decoded_in_owned_process_without_changing_newlines(tmp_path, monkeypatch):
    import asyncio

    from agentflow_core.document_parsing.native_parser import NativeDocumentParseError
    from agentflow_core.knowledge.sources.file import extract_file_bytes, extract_file_document

    processes = []
    spawn = asyncio.create_subprocess_exec

    async def record_worker(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_worker)
    source = tmp_path / "ledger.csv"
    raw = 'city,note\r\nMontréal,"first\r\nsecond"\rfinal,complete 🦉'.encode()
    source.write_bytes(raw)
    text, metadata, document_type = await extract_file_document(str(source), full_source=True)
    assert (text, metadata, document_type) == (raw.decode().replace("\r\n", "\n").replace("\r", "\n"), {}, "csv")
    assert await extract_file_bytes(raw, source_name="ledger.csv") == raw.decode()
    assert len(processes) == 2
    with pytest.raises(NativeDocumentParseError, match="Document extraction failed"):
        await extract_file_bytes(b"invalid UTF8: \xff", source_name="notes.txt")
    assert len(processes) == 3
    assert all(process.returncode == 0 for process in processes)


@pytest.mark.parametrize(
    ("reader", "options", "unused"),
    [
        ("document_metadata", {"content": "# Title"}, {"agentflow_core.config.settings", "bs4", "requests"}),
        ("docx", {}, {"agentflow_core.config.settings", "pandas", "numpy"}),
    ],
)
async def test_a_reader_process_loads_only_what_its_document_needs(tmp_path, reader, options, unused):
    """Every parsed document starts its own process, so an import its reader does not use is paid per document."""
    source = tmp_path / ("guide.docx" if reader == "docx" else "guide.md")
    if reader == "docx":
        document = docx.Document()
        document.add_paragraph("Title")
        document.save(str(source))
    else:
        source.write_text(options["content"])
    result_path = tmp_path / "result.json"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *("-X", "importtime", "-m", "agentflow_core.native_parser_worker", str(result_path), "60", "2048"),
        cwd=Path(__file__).resolve().parents[3],
        stdin=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    request = {"reader": reader, "path": str(source), "options": options, "package_max_bytes": 1_000_000}
    _, imports = await process.communicate(json.dumps(request).encode())

    assert "Title" in json.dumps(json.loads(result_path.read_text())["result"])
    loaded = {line.rsplit("|", 1)[-1].strip() for line in imports.decode().splitlines()}
    assert "agentflow_core.document_parsing.office_package" in loaded
    assert not loaded & unused
