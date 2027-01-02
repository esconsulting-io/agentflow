"""One native reader per process. Input is a fixed operation plus data, never executable code.

Reader modules are imported inside the reader that needs them, after the process
limits are set: each worker loads only its own parser stack, and that load is
already bounded by the CPU and memory limits.
"""

import asyncio
import base64
from collections.abc import Callable
from dataclasses import asdict
import hashlib
from importlib import import_module
import json
from pathlib import Path
import resource
import subprocess
import sys
from typing import Any
import zipfile

_BINARY_READERS = ("pptx_prepare", "office_convert", "slide_archive", "slide_decode", "source_zip", "html_pdf")
_IMAGE_READERS = ("image_inspect", "image_normalize", "image_encode")

Request = dict[str, Any]


def _set_process_limits(cpu_seconds: str, memory_mb: str) -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (int(cpu_seconds), int(cpu_seconds)))
    if sys.platform == "linux":
        memory_bytes = int(memory_mb) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))


def _set_output_limit(reader: str) -> None:
    from agentflow_core.document_parsing.parser_transport import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        MAX_NATIVE_BINARY_BYTES,
        MAX_NATIVE_MESSAGE_BYTES,
        MAX_NATIVE_SLIDE_DECODE_BYTES,
    )

    file_limit = MAX_NATIVE_BINARY_BYTES if reader in _BINARY_READERS else MAX_NATIVE_MESSAGE_BYTES
    if reader == "slide_decode":
        file_limit = MAX_NATIVE_SLIDE_DECODE_BYTES
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))


def _read_attachment(request: Request) -> Any:
    from agentflow_core.document_parsing.text_readers import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        _parse_csv_file,
        _parse_html_file,
        _parse_json_file,
        _parse_text_file,
    )

    readers = {
        "attachment_text": _parse_text_file,
        "attachment_json": _parse_json_file,
        "attachment_html": _parse_html_file,
        "attachment_csv": _parse_csv_file,
    }
    return readers[request["reader"]](request["path"], **request["options"])


def _read_structured_chunks(request: Request) -> Any:
    from agentflow_core.document_parsing.parser_transport import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        decode_result,
    )
    from agentflow_core.knowledge.chunking import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        ChunkingConfig,
        ChunkingStrategy,
        HtmlChunker,
        JsonChunker,
    )

    config = ChunkingConfig.model_validate(request["options"]["config"])
    chunkers = {ChunkingStrategy.JSON: JsonChunker, ChunkingStrategy.HTML: HtmlChunker}
    chunker = chunkers[config.strategy](config)
    return [
        chunk.model_dump()
        for chunk in chunker.chunk_text(
            Path(request["path"]).read_bytes().decode("utf-8"), decode_result(request["options"]["metadata"])
        )
    ]


def _read_website_html(request: Request) -> Any:
    from agentflow_core.document_parsing.text_readers import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        read_website_html,
    )

    return read_website_html(request["path"], **request["options"])


def _extract_source_zip(request: Request) -> Any:
    from agentflow_core.knowledge.upload_staging import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        safe_extract_zip,
    )

    return [
        str(path)
        for path in safe_extract_zip(
            request["path"],
            request["options"]["extract_dir"],
            allowed_extensions=set(request["options"]["allowed_extensions"]),
        )
    ]


def _read_knowledge_text(request: Request) -> Any:
    with Path(request["path"]).open(
        encoding="utf-8", newline="" if request["options"]["preserve_newlines"] else None
    ) as source:
        return source.read()


def _read_knowledge_html(request: Request) -> Any:
    from bs4 import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        BeautifulSoup,
    )

    from agentflow_core.document_parsing.html_text import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        extract_html_text,
    )

    soup = BeautifulSoup(Path(request["path"]).read_text(encoding="utf-8"), "html.parser")
    return extract_html_text(soup, full_document=True), {}


def _convert_office(request: Request) -> Any:
    from agentflow_core.document_parsing.slide_errors import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        SlidePreparationError,
    )

    options = request["options"]
    completed = subprocess.run(
        [options["executable"], *options["arguments"]],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if completed.returncode != 0:
        raise SlidePreparationError("PowerPoint rendering failed")
    return True


def _write_document_binary(request: Request) -> Any:
    options = dict(request["options"])
    output_path = options.pop("output_path")
    if request["reader"] == "pptx_prepare":
        from agentflow_core.knowledge.sources.slide_package import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            prepare_render_package,
        )

        binary = prepare_render_package(Path(request["path"]).read_bytes(), **options)
    elif request["reader"] == "slide_archive":
        from agentflow_core.document_parsing.slide_archive import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            _render_archive,
        )

        binary = _render_archive(Path(request["path"]), **options)
    elif request["reader"] == "html_pdf":
        renderer = import_module("agentflow_core.document_parsing.html_pdf")
        with asyncio.Runner() as runner:
            binary = renderer.render_html_pdf(Path(request["path"]).read_text(encoding="utf-8"), runner=runner)
    else:
        from agentflow_core.document_parsing.slide_archive import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            decode_archive_payload,
        )

        binary = decode_archive_payload(Path(request["path"]).read_bytes(), **options)
    Path(output_path).write_bytes(binary)
    return {"size": len(binary), "sha256": hashlib.sha256(binary).hexdigest()}


def _read_document_metadata(request: Request) -> Any:
    import asyncio  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits

    from agentflow_core.document_parsing import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        office_package as ooxml,
    )
    from agentflow_core.knowledge.metadata_extractor import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        metadata_extractor,
    )

    ooxml.validate_office_file(request["path"], max_bytes=request["package_max_bytes"])
    return asdict(asyncio.run(metadata_extractor.extract_metadata(request["path"], **request["options"])))


def _read_docx(request: Request) -> Any:
    from agentflow_core.document_parsing.office_readers import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        _read_docx_sync,
    )

    return _read_docx_sync(request["path"], package_max_bytes=request["package_max_bytes"])


def _read_xlsx(request: Request) -> Any:
    from agentflow_core.document_parsing.office_readers import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        _read_excel_sync,
    )

    return _read_excel_sync(request["path"], **request["options"], package_max_bytes=request["package_max_bytes"])


def _read_xlsx_preview(request: Request) -> Any:
    from agentflow_core.document_parsing.office_readers import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        _read_excel_preview_sync,
    )

    preview = _read_excel_preview_sync(request["path"], package_max_bytes=request["package_max_bytes"])
    return (preview.pop("text"), preview)


def _read_xlsx_snapshot(request: Request) -> Any:
    from agentflow_core.document_parsing.office_readers import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        _read_excel_snapshot_sync,
    )

    return _read_excel_snapshot_sync(request["path"], package_max_bytes=request["package_max_bytes"])


def _read_pptx(request: Request) -> Any:
    from agentflow_core.document_parsing.office_readers import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        _read_powerpoint_sync,
        presentation_style,
    )

    if request["options"].get("reference_style"):
        return presentation_style(request["path"])
    return _read_powerpoint_sync(request["path"], package_max_bytes=request["package_max_bytes"])


def _read_pdf(request: Request) -> Any:
    from agentflow_core.document_parsing.pdf_reader import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        read_pdf_text,
    )

    return read_pdf_text(request["path"], **request["options"])


def _preflight_pdf(request: Request) -> Any:
    from agentflow_core.document_parsing.pdf_reader import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        preflight_pdf_images,
    )

    return preflight_pdf_images(request["path"], **request["options"])


def _read_pdf_pages(request: Request) -> Any:
    from agentflow_core.utils import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        pdf_pages,
    )

    options = request["options"]
    if request["reader"] == "pdf_render":
        from agentflow_core.document_parsing.pdf_render import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            SlideCrop,
            render_pages,
        )

        crop = SlideCrop.model_validate(options["crop"]) if options["crop"] is not None else None
        return render_pages(Path(request["path"]).read_bytes(), options["numbers"], crop=crop)
    with pdf_pages.open_pdf(request["path"]) as pdf:
        return (
            len(pdf)
            if request["reader"] == "pdf_info"
            else [pdf_pages.page_text(pdf[number - 1]) for number in options["numbers"]]
        )


def _read_image_detail(request: Request) -> Any:
    from agentflow_core.document_parsing.image_text_policy import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        detail_image_views,
    )

    return detail_image_views(Path(request["path"]).read_bytes())


def _read_image(request: Request) -> Any:
    from agentflow_core.document_parsing.image_reader import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        detail_for_image,
        get_image_mime_type,
        inspect_image_file,
        normalized_image,
    )

    metadata = inspect_image_file(request["path"], **request["options"])
    if request["reader"] == "image_inspect":
        return asdict(metadata)
    if request["reader"] == "image_encode":
        return (
            f"data:{get_image_mime_type(request['path'])};base64,"
            + base64.b64encode(Path(request["path"]).read_bytes()).decode("ascii"),
            {},
        )
    image, mime_type = normalized_image(request["path"], metadata)
    original = Path(request["path"])
    return (
        f"data:{mime_type};base64,{base64.b64encode(image).decode('ascii')}",
        {
            "sha256": hashlib.sha256(original.read_bytes()).hexdigest(),
            "auto_detail": detail_for_image(metadata, original.stat().st_size),
        },
    )


_READERS: dict[str, Callable[[Request], Any]] = {
    "structured_chunks": _read_structured_chunks,
    "website_html": _read_website_html,
    "source_zip": _extract_source_zip,
    "knowledge_text": _read_knowledge_text,
    "knowledge_html": _read_knowledge_html,
    "office_convert": _convert_office,
    "pptx_prepare": _write_document_binary,
    "slide_archive": _write_document_binary,
    "slide_decode": _write_document_binary,
    "html_pdf": _write_document_binary,
    "document_metadata": _read_document_metadata,
    "docx": _read_docx,
    "xlsx": _read_xlsx,
    "xlsx_preview": _read_xlsx_preview,
    "xlsx_snapshot": _read_xlsx_snapshot,
    "pptx": _read_pptx,
    "pdf": _read_pdf,
    "pdf_preflight": _preflight_pdf,
    "pdf_info": _read_pdf_pages,
    "pdf_page_texts": _read_pdf_pages,
    "pdf_render": _read_pdf_pages,
    "image_detail": _read_image_detail,
    **dict.fromkeys(_IMAGE_READERS, _read_image),
}


def _run_reader(request: Request) -> Any:
    reader = request["reader"]
    if reader.startswith("attachment_"):
        return _read_attachment(request)
    handler = _READERS.get(reader)
    if handler is None:
        raise ValueError("Unknown native reader")
    return handler(request)


def _unexpected_error_envelope(reader: str, exc: Exception) -> dict[str, Any]:
    """Map a reader failure to its fixed native error contract; anything else is ``parse_failed``."""
    envelope: dict[str, Any] = {"error": "parse_failed"}
    if reader == "structured_chunks":
        from agentflow_core.knowledge_errors import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            ChunkingError,
        )
        from agentflow_core.security.redaction import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            redact_text,
        )

        if isinstance(exc, ChunkingError):
            envelope = {"error": "chunking", "message": redact_text(str(exc)), "strategy": exc.chunking_strategy}
    if reader == "slide_decode":
        from agentflow_core.document_parsing.slide_archive import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            SlideAssetError,
        )

        if isinstance(exc, SlideAssetError):
            envelope = {"error": "slide_assets", "message": str(exc)}
    if reader == "source_zip":
        from agentflow_core.knowledge_errors import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            ZipExtractionError,
        )
        from agentflow_core.security.redaction import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            redact_text,
        )

        if isinstance(exc, ZipExtractionError):
            envelope = {"error": "source_zip", "message": redact_text(str(exc)), "status_code": exc.status_code}
    if reader in _IMAGE_READERS and isinstance(exc, ValueError):
        envelope = {"error": "image_input", "message": str(exc)}
    if reader == "image_detail":
        from agentflow_core.document_parsing.image_text_policy import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            ImageTextExtractionError,
        )

        if isinstance(exc, ImageTextExtractionError):
            envelope = {"error": "image_text", "message": str(exc)}
    if reader.startswith("pdf"):
        import pypdfium2 as pdfium  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits

        from agentflow_core.document_parsing.image_text_policy import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
            ImageTextExtractionError,
        )

        if isinstance(exc, pdfium.PdfiumError):
            envelope = {"error": "pdfium", "code": exc.err_code, "message": str(exc)}
        elif isinstance(exc, ValueError) and str(exc) == "PDF is encrypted and cannot be read without a password":
            envelope = {"error": "encrypted_pdf"}
        elif isinstance(exc, ImageTextExtractionError):
            envelope = {"error": "image_text", "message": str(exc)}
    return envelope


def main() -> None:
    result_path, cpu_seconds, memory_mb = sys.argv[1:]
    _set_process_limits(cpu_seconds, memory_mb)

    from agentflow_core.document_parsing import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        office_package as ooxml,
    )
    from agentflow_core.document_parsing.parser_transport import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        MAX_NATIVE_MESSAGE_BYTES,
        encode_result,
    )
    from agentflow_core.document_parsing.slide_errors import (  # noqa: PLC0415  # LAYER-1[parser-worker]: load the selected reader dependencies only after applying resource limits
        SlidePreparationError,
    )

    request = json.loads(sys.stdin.read(MAX_NATIVE_MESSAGE_BYTES + 1))
    _set_output_limit(request["reader"])
    try:
        envelope: dict[str, Any] = {"result": encode_result(_run_reader(request))}
    except ooxml.OfficePackageError as exc:
        envelope = {"error": "office_package", "message": str(exc)}
    except SlidePreparationError as exc:
        envelope = {"error": "slide_package", "message": str(exc)}
    except zipfile.BadZipFile:
        envelope = {"error": "bad_zip"}
    except FileNotFoundError:
        envelope = {"error": "missing_file"}
    # allow[ERR-5/broad-catch-no-traceback:sandbox-envelope]: the parent logs the parse_failed envelope
    except Exception as exc:  # noqa: BLE001 — only fixed native error contracts cross the boundary
        envelope = _unexpected_error_envelope(request["reader"], exc)
    Path(result_path).write_text(json.dumps(envelope, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
