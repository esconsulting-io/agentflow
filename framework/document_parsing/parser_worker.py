"""One native reader per process. Input is a fixed operation plus data, never executable code."""

import base64
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import resource
import subprocess
import sys
import zipfile


def main() -> None:
    result_path, cpu_seconds, memory_mb = sys.argv[1:]
    resource.setrlimit(resource.RLIMIT_CPU, (int(cpu_seconds), int(cpu_seconds)))
    if sys.platform == "linux":
        memory_bytes = int(memory_mb) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))

    from framework.document_parsing import office_package as ooxml
    from framework.document_parsing.parser_transport import (
        MAX_NATIVE_BINARY_BYTES,
        MAX_NATIVE_MESSAGE_BYTES,
        MAX_NATIVE_SLIDE_DECODE_BYTES,
        encode_result,
    )
    from framework.knowledge.sources.slide_errors import SlidePreparationError

    request = json.loads(sys.stdin.read(MAX_NATIVE_MESSAGE_BYTES + 1))
    binary_job = request["reader"] in ("pptx_prepare", "office_convert", "slide_archive", "slide_decode", "source_zip")
    file_limit = MAX_NATIVE_BINARY_BYTES if binary_job else MAX_NATIVE_MESSAGE_BYTES
    if request["reader"] == "slide_decode":
        file_limit = MAX_NATIVE_SLIDE_DECODE_BYTES
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
    package_max_bytes = request["package_max_bytes"]
    try:
        if request["reader"].startswith("attachment_"):
            from framework.document_parsing.text_readers import (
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
            result = readers[request["reader"]](request["path"], **request["options"])
        elif request["reader"] == "structured_chunks":
            from framework.document_parsing.parser_transport import decode_result
            from framework.knowledge.chunking import ChunkingConfig, ChunkingStrategy, HtmlChunker, JsonChunker

            config = ChunkingConfig.model_validate(request["options"]["config"])
            chunkers = {ChunkingStrategy.JSON: JsonChunker, ChunkingStrategy.HTML: HtmlChunker}
            chunker = chunkers[config.strategy](config)
            result = [
                chunk.model_dump()
                for chunk in chunker.chunk_text(
                    Path(request["path"]).read_bytes().decode("utf-8"), decode_result(request["options"]["metadata"])
                )
            ]
        elif request["reader"] == "website_html":
            from framework.document_parsing.text_readers import read_website_html

            result = read_website_html(request["path"], **request["options"])
        elif request["reader"] == "source_zip":
            from framework.knowledge.upload_staging import safe_extract_zip

            result = [
                str(path)
                for path in safe_extract_zip(
                    request["path"],
                    request["options"]["extract_dir"],
                    allowed_extensions=set(request["options"]["allowed_extensions"]),
                )
            ]
        elif request["reader"] == "knowledge_text":
            with Path(request["path"]).open(
                encoding="utf-8", newline="" if request["options"]["preserve_newlines"] else None
            ) as source:
                result = source.read()
        elif request["reader"] == "knowledge_html":
            from bs4 import BeautifulSoup

            from framework.knowledge.sources.html_text import extract_html_text

            soup = BeautifulSoup(Path(request["path"]).read_text(encoding="utf-8"), "html.parser")
            result = extract_html_text(soup, full_document=True), {}
        elif request["reader"] == "office_convert":
            options = request["options"]
            completed = subprocess.run(
                [options["executable"], *options["arguments"]],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if completed.returncode != 0:
                raise SlidePreparationError("PowerPoint rendering failed")
            result = True
        elif request["reader"] in ("pptx_prepare", "slide_archive", "slide_decode"):
            options = dict(request["options"])
            output_path = options.pop("output_path")
            if request["reader"] == "pptx_prepare":
                from framework.knowledge.sources.slide_package import prepare_render_package

                binary = prepare_render_package(Path(request["path"]).read_bytes(), **options)
            elif request["reader"] == "slide_archive":
                from framework.document_parsing.slide_archive import _render_archive

                binary = _render_archive(Path(request["path"]), **options)
            else:
                from framework.document_parsing.slide_archive import decode_archive_payload

                binary = decode_archive_payload(Path(request["path"]).read_bytes(), **options)
            Path(output_path).write_bytes(binary)
            result = {"size": len(binary), "sha256": hashlib.sha256(binary).hexdigest()}
        elif request["reader"] == "document_metadata":
            import asyncio

            from framework.knowledge.metadata_extractor import metadata_extractor

            ooxml.validate_office_file(request["path"], max_bytes=package_max_bytes)
            result = asdict(asyncio.run(metadata_extractor.extract_metadata(request["path"], **request["options"])))
        elif request["reader"] == "docx":
            from framework.document_parsing.office_readers import _read_docx_sync

            result = _read_docx_sync(request["path"], package_max_bytes=package_max_bytes)
        elif request["reader"] == "xlsx":
            from framework.document_parsing.office_readers import _read_excel_sync

            result = _read_excel_sync(request["path"], **request["options"], package_max_bytes=package_max_bytes)
        elif request["reader"] == "xlsx_preview":
            from framework.document_parsing.office_readers import _read_excel_preview_sync

            preview = _read_excel_preview_sync(request["path"], package_max_bytes=package_max_bytes)
            result = (preview.pop("text"), preview)
        elif request["reader"] == "xlsx_snapshot":
            from framework.document_parsing.office_readers import _read_excel_snapshot_sync

            result = _read_excel_snapshot_sync(request["path"], package_max_bytes=package_max_bytes)
        elif request["reader"] == "pptx":
            from framework.document_parsing.office_readers import _read_powerpoint_sync

            result = _read_powerpoint_sync(request["path"], package_max_bytes=package_max_bytes)
        elif request["reader"] == "pdf":
            from framework.document_parsing.pdf_reader import read_pdf_text

            result = read_pdf_text(request["path"], **request["options"])
        elif request["reader"] == "pdf_preflight":
            from framework.document_parsing.pdf_reader import preflight_pdf_images

            result = preflight_pdf_images(request["path"], **request["options"])
        elif request["reader"] in ("pdf_info", "pdf_page_texts", "pdf_render"):
            from framework.utils import pdf_pages

            options = request["options"]
            if request["reader"] == "pdf_render":
                from framework.document_parsing.pdf_render import SlideCrop, render_pages

                crop = SlideCrop.model_validate(options["crop"]) if options["crop"] is not None else None
                result = render_pages(Path(request["path"]).read_bytes(), options["numbers"], crop=crop)
            else:
                with pdf_pages.open_pdf(request["path"]) as pdf:
                    result = (
                        len(pdf)
                        if request["reader"] == "pdf_info"
                        else [pdf_pages.page_text(pdf[number - 1]) for number in options["numbers"]]
                    )
        elif request["reader"] == "image_detail":
            from framework.knowledge.sources.image_text import _detail_image_views

            result = _detail_image_views(Path(request["path"]).read_bytes())
        elif request["reader"] in ("image_inspect", "image_normalize", "image_encode"):
            from framework.document_parsing.image_reader import detail_for_image, inspect_image_file, normalized_image

            metadata = inspect_image_file(request["path"], **request["options"])
            if request["reader"] == "image_inspect":
                result = asdict(metadata)
            elif request["reader"] == "image_encode":
                from framework.document_parsing.image_reader import get_image_mime_type

                result = (
                    f"data:{get_image_mime_type(request['path'])};base64,"
                    + base64.b64encode(Path(request["path"]).read_bytes()).decode("ascii"),
                    {},
                )
            else:
                image, mime_type = normalized_image(request["path"], metadata)
                original = Path(request["path"])
                result = (
                    f"data:{mime_type};base64,{base64.b64encode(image).decode('ascii')}",
                    {
                        "sha256": hashlib.sha256(original.read_bytes()).hexdigest(),
                        "auto_detail": detail_for_image(metadata, original.stat().st_size),
                    },
                )
        else:
            raise ValueError("Unknown native reader")
        envelope = {"result": encode_result(result)}
    except ooxml.OfficePackageError as exc:
        envelope = {"error": "office_package", "message": str(exc)}
    except SlidePreparationError as exc:
        envelope = {"error": "slide_package", "message": str(exc)}
    except zipfile.BadZipFile:
        envelope = {"error": "bad_zip"}
    except FileNotFoundError:
        envelope = {"error": "missing_file"}
    except Exception as exc:  # noqa: BLE001 — only fixed native error contracts cross the boundary
        envelope = {"error": "parse_failed"}
        if request["reader"] == "structured_chunks":
            from framework.knowledge.exceptions import ChunkingError
            from framework.security.redaction import redact_text

            if isinstance(exc, ChunkingError):
                envelope = {"error": "chunking", "message": redact_text(str(exc)), "strategy": exc.chunking_strategy}
        if request["reader"] == "slide_decode":
            from framework.document_parsing.slide_archive import SlideAssetError

            if isinstance(exc, SlideAssetError):
                envelope = {"error": "slide_assets", "message": str(exc)}
        if request["reader"] == "source_zip":
            from framework.knowledge.upload_staging import ZipExtractionError
            from framework.security.redaction import redact_text

            if isinstance(exc, ZipExtractionError):
                envelope = {"error": "source_zip", "message": redact_text(str(exc)), "status_code": exc.status_code}
        if request["reader"] in ("image_inspect", "image_normalize", "image_encode") and isinstance(exc, ValueError):
            envelope = {"error": "image_input", "message": str(exc)}
        if request["reader"] == "image_detail":
            from framework.knowledge.sources.image_text import ImageTextExtractionError

            if isinstance(exc, ImageTextExtractionError):
                envelope = {"error": "image_text", "message": str(exc)}
        if request["reader"].startswith("pdf"):
            import pypdfium2 as pdfium

            from framework.knowledge.sources.image_text import ImageTextExtractionError

            if isinstance(exc, pdfium.PdfiumError):
                envelope = {"error": "pdfium", "code": exc.err_code, "message": str(exc)}
            elif isinstance(exc, ValueError) and str(exc) == "PDF is encrypted and cannot be read without a password":
                envelope = {"error": "encrypted_pdf"}
            elif isinstance(exc, ImageTextExtractionError):
                envelope = {"error": "image_text", "message": str(exc)}
    Path(result_path).write_text(json.dumps(envelope, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
