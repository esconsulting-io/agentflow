"""Killable native document readers, separate from accounted provider work."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from typing import Any, Literal
import zipfile

from agentflow_core import native_parser_worker
from agentflow_core.config import environment as envvars
from agentflow_core.config.settings import settings
from agentflow_core.core_paths import IMPORT_ROOT
from agentflow_core.document_parsing.image_text_policy import ImageTextExtractionError
from agentflow_core.document_parsing.office_package import MAX_EXPANDED_PACKAGE_BYTES, OfficePackageError
from agentflow_core.document_parsing.parser_transport import (
    MAX_NATIVE_BINARY_BYTES,
    MAX_NATIVE_MESSAGE_BYTES,
    MAX_NATIVE_SLIDE_DECODE_BYTES,
    decode_result,
)
from agentflow_core.document_parsing.slide_archive import SlideAssetError
from agentflow_core.document_parsing.slide_errors import SlidePreparationError
from agentflow_core.knowledge_errors import ChunkingError, ZipExtractionError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.loop_local import LoopLocal
from agentflow_core.utils.subprocess_io import communicate_bounded

NativeReader = Literal[
    "attachment_text",
    "attachment_json",
    "attachment_html",
    "attachment_csv",
    "knowledge_html",
    "knowledge_text",
    "document_metadata",
    "website_html",
    "docx",
    "xlsx",
    "xlsx_preview",
    "xlsx_snapshot",
    "pptx",
    "pdf",
    "pdf_preflight",
    "image_inspect",
    "image_normalize",
    "image_encode",
    "image_detail",
    "pdf_info",
    "pdf_page_texts",
    "pdf_render",
    "office_convert",
    "html_pdf",
    "pptx_prepare",
    "slide_archive",
    "slide_decode",
    "source_zip",
    "structured_chunks",
]
# The html_pdf job's input limit: checked by the caller before dispatch and again inside the worker.
MAX_HTML_PDF_INPUT_BYTES = 2 * 1024 * 1024
# A contended semaphore holds its event loop. Weak values avoid retaining a closed loop through that back-reference.
_CAPACITY: LoopLocal[asyncio.Semaphore] = LoopLocal(
    lambda: asyncio.Semaphore(settings.DOCUMENT_PARSER_CONCURRENCY), while_used=True
)
logger = get_logger()


class NativeDocumentParseError(ValueError):
    """Document extraction failed within the declared resource boundary."""


def _parser_capacity() -> asyncio.Semaphore:
    return _CAPACITY.get()


async def _stop_parser(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await await_cancellation_safe(process.wait())


async def _run_native_parser_admitted(
    reader: NativeReader,
    file_path: str,
    *,
    package_max_bytes: int | None = None,
    wall_seconds: float | None = None,
    **options: Any,
) -> Any:
    # Image preflight renders every occurrence before any provider work, so a
    # supported large guide needs a whole-document budget, including CPU time.
    cpu_seconds = (
        settings.PDF_IMAGE_CAPTURE_TIMEOUT_SECONDS
        if reader == "pdf_preflight"
        else settings.DOCUMENT_PARSER_CPU_SECONDS
    )
    timeout = (
        settings.PDF_IMAGE_CAPTURE_TIMEOUT_SECONDS
        if reader == "pdf_preflight"
        else settings.DOCUMENT_PARSER_WALL_SECONDS
    )
    if wall_seconds is not None:
        timeout = min(timeout, wall_seconds)
    payload = json.dumps(
        {
            "reader": reader,
            "path": str(Path(file_path).absolute()),  # noqa: ASYNC240  # ASYNC-1[path-absolutization]: reads cwd only, no file I/O
            "options": options,
            "package_max_bytes": MAX_EXPANDED_PACKAGE_BYTES if package_max_bytes is None else package_max_bytes,
        },
        ensure_ascii=False,
        allow_nan=False,
    ).encode()
    if len(payload) > MAX_NATIVE_MESSAGE_BYTES:
        raise NativeDocumentParseError("Document parser input metadata exceeds its 64 MB resource budget.")
    with tempfile.TemporaryDirectory(prefix="agentflow_parser_") as directory:
        result_path = Path(directory) / "result.json"
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            native_parser_worker.__name__,
            str(result_path),
            str(cpu_seconds),
            str(settings.DOCUMENT_PARSER_MEMORY_MB),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            env={
                "PATH": os.defpath,
                "PYTHONPATH": str(IMPORT_ROOT),
                "PYTHONSAFEPATH": "1",
                "LANG": "C.UTF-8",
                "PYTHON_DOTENV_DISABLED": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                **(
                    {"DYLD_FALLBACK_LIBRARY_PATH": library_path}
                    if sys.platform == "darwin" and (library_path := envvars.DYLD_FALLBACK_LIBRARY_PATH.get())
                    else {}
                ),
                # Token sizing uses the host's existing asset cache, including a configured or platform temp directory.
                "TIKTOKEN_CACHE_DIR": envvars.TIKTOKEN_CACHE_DIR.get(
                    envvars.DATA_GYM_CACHE_DIR.get(str(Path(tempfile.gettempdir()) / "data-gym-cache")),
                ),
            },
        )
        try:
            # The worker returns its result through result_path; stdout and stderr are DEVNULL, so no pipe output
            # is expected and a cap of zero holds.
            await asyncio.wait_for(
                communicate_bounded(process, payload, max_stdout_bytes=0, max_stderr_bytes=0),
                timeout=timeout,
            )
        except BaseException:
            await _stop_parser(process)
            raise
        if process.returncode != 0 or not result_path.is_file():
            await _stop_parser(process)
            logger.warning(
                "Native document parser stopped before returning a result",
                event="documents.native_parser.stopped",
                data={"reader": reader, "exit_code": process.returncode},
            )
            raise NativeDocumentParseError("Document extraction exceeded its resource limits or the parser stopped.")
        if result_path.stat().st_size > MAX_NATIVE_MESSAGE_BYTES:
            raise NativeDocumentParseError("Extracted document exceeds the 64 MB parser result budget. Split the file.")
        envelope = json.loads(await asyncio.to_thread(result_path.read_text, encoding="utf-8"))
        if envelope.get("error") == "office_package":
            raise OfficePackageError(envelope["message"])
        if envelope.get("error") == "slide_package":
            raise SlidePreparationError(envelope["message"])
        if envelope.get("error") == "slide_assets":
            raise SlideAssetError(envelope["message"])
        if envelope.get("error") == "chunking":
            raise ChunkingError(envelope["message"], chunking_strategy=envelope["strategy"])
        if envelope.get("error") == "source_zip":
            raise ZipExtractionError(envelope["message"], status_code=envelope["status_code"])
        if envelope.get("error") == "bad_zip":
            raise zipfile.BadZipFile("Document is not a valid ZIP package.")
        if envelope.get("error") == "missing_file":
            raise FileNotFoundError("Document file was not found.")
        if envelope.get("error") == "image_text":
            raise ImageTextExtractionError(envelope["message"])
        if envelope.get("error") == "image_input":
            raise ValueError(envelope["message"])
        if envelope.get("error") == "encrypted_pdf":
            raise ValueError("PDF is encrypted and cannot be read without a password")
        if envelope.get("error") == "pdfium":
            import pypdfium2 as pdfium  # noqa: PLC0415  # LAYER-1[optional-sdk]: native pdfium loads only to re-raise a worker error

            raise pdfium.PdfiumError(envelope["message"], err_code=envelope["code"])
        if "error" in envelope:
            raise NativeDocumentParseError("Document extraction failed. Check the file and retry.")
        return decode_result(envelope["result"])


async def run_native_parser(
    reader: NativeReader,
    file_path: str,
    *,
    package_max_bytes: int | None = None,
    wall_seconds: float | None = None,
    **options: Any,
) -> Any:
    async with _parser_capacity():
        return await _run_native_parser_admitted(
            reader, file_path, package_max_bytes=package_max_bytes, wall_seconds=wall_seconds, **options
        )


async def read_native_document(
    reader: NativeReader, file_path: str, *, package_max_bytes: int | None = None, **options: Any
) -> tuple[str, dict]:
    result = await run_native_parser(reader, file_path, package_max_bytes=package_max_bytes, **options)
    if (
        not isinstance(result, tuple)
        or len(result) != 2
        or not isinstance(result[0], str)
        or not isinstance(result[1], dict)
    ):
        raise NativeDocumentParseError("Document parser returned invalid results.")
    return result


@asynccontextmanager
async def _native_input(payload: bytes) -> AsyncIterator[str]:
    with tempfile.NamedTemporaryFile(prefix="agentflow_parser_input_", suffix=".pdf") as source:
        await await_cancellation_safe(asyncio.to_thread(Path(source.name).write_bytes, payload))
        yield source.name


async def run_native_parser_bytes(reader: NativeReader, payload: bytes, **options: Any) -> Any:
    """Retain a local byte source until the native child has completed or been reaped."""
    async with _parser_capacity(), _native_input(payload) as source:
        return await _run_native_parser_admitted(reader, source, **options)


async def run_native_binary_job(
    reader: NativeReader, file_path: str | None = None, *, payload: bytes | None = None, **options: Any
) -> bytes:
    """Retain a verified binary output outside the JSON envelope; slide assets support up to 128 MiB."""
    if (file_path is None) == (payload is None):
        raise ValueError("Provide exactly one native parser path or byte payload")
    async with _parser_capacity():
        output_limit = MAX_NATIVE_SLIDE_DECODE_BYTES if reader == "slide_decode" else MAX_NATIVE_BINARY_BYTES
        with tempfile.NamedTemporaryFile(prefix="agentflow_parser_output_") as output:
            if payload is None:
                assert file_path is not None
                receipt = await _run_native_parser_admitted(reader, file_path, output_path=output.name, **options)
            else:
                async with _native_input(payload) as source:
                    receipt = await _run_native_parser_admitted(reader, source, output_path=output.name, **options)
            if (
                not isinstance(receipt, dict)
                or set(receipt) != {"size", "sha256"}
                or type(receipt["size"]) is not int
                or not 0 < receipt["size"] <= output_limit
                or (await asyncio.to_thread(Path(output.name).stat)).st_size != receipt["size"]
            ):
                raise NativeDocumentParseError("Document parser returned invalid binary output.")

            def read_verified() -> bytes:
                data = Path(output.name).read_bytes()
                if hashlib.sha256(data).hexdigest() != receipt["sha256"]:
                    raise NativeDocumentParseError("Document parser binary output checksum differs.")
                return data

            return await await_cancellation_safe(asyncio.to_thread(read_verified))


async def extract_native_source_zip(
    file_path: str, *, allowed_extensions: set[str]
) -> tuple[tempfile.TemporaryDirectory, list[str]]:
    """Transfer ownership of extracted source files only after a successful worker exit."""
    async with _parser_capacity():
        directory = tempfile.TemporaryDirectory(prefix="kb_zip_")
        try:
            paths = await _run_native_parser_admitted(
                "source_zip", file_path, extract_dir=directory.name, allowed_extensions=sorted(allowed_extensions)
            )
        except BaseException:
            await await_cancellation_safe(asyncio.to_thread(directory.cleanup))
            raise
        return directory, paths
