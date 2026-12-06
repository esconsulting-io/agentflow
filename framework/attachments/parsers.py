"""Async attachment parsers that turn an uploaded file into LLM-ready text.

Every parser implements ``FileParser``: ``parse`` returns a preview bounded by
``MAX_TEXT_LENGTH`` (and, for tabular files, by rows, columns, and bytes), and
``parse_full`` returns the complete text where the format allows it.
"""

import asyncio
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import pypdfium2 as pdfium

from framework.attachments.policy import MAX_ATTACHMENT_FILE_SIZE_BYTES
from framework.document_parsing.native_parser import read_native_document, run_native_parser
from framework.document_parsing.preview import (
    MAX_PREVIEW_BYTES as MAX_PREVIEW_BYTES,
    MAX_PREVIEW_CELL_CHARS as MAX_PREVIEW_CELL_CHARS,
    MAX_PREVIEW_COLUMNS as MAX_PREVIEW_COLUMNS,
    MAX_PREVIEW_ROWS as MAX_PREVIEW_ROWS,
    MAX_TEXT_LENGTH,
    _mark_preview_truncated,
    truncate_context_text,
)
from framework.document_parsing.text_readers import (
    _drop_partial_utf8_tail as _drop_partial_utf8_tail,
    _extract_html_title as _extract_html_title,
    _last_csv_record_end as _last_csv_record_end,
    _parse_html_file as _parse_html_file,
    _parse_json_file as _parse_json_file,
    _parse_text_file as _parse_text_file,
    _read_bounded_preview_chunk as _read_bounded_preview_chunk,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.vision.analyzer import VisionAnalysisError, VisionAnalyzer
from framework.vision.image_utils import ImageMetadata, inspect_image_file, inspect_image_file_async
from framework.vision.types import MAX_IMAGE_SIZE

logger = get_logger()


class AttachmentParseError(Exception):
    """A parser could not extract text from a file it supports."""


def preview_full_document(full: dict[str, Any], max_length: int | None = MAX_TEXT_LENGTH) -> dict[str, Any]:
    """Derive a bounded preview from an already extracted full document without parsing it again."""
    text = full["text"]
    return _mark_preview_truncated(
        {**full, "text": truncate_context_text(text, max_length)},
        max_length is not None and len(text) > max_length,
    )


class PDFParser:
    """PDF parser using PDFium."""

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        try:
            text, metadata = await read_native_document("pdf", file_path, style="attachment", max_length=max_length)
            page_count, page_truncated = metadata["page_count"], metadata["page_truncated"]

            raw_text_length = len(text)
            text = truncate_context_text(text, max_length)

            return _mark_preview_truncated(
                {
                    "text": text,
                    "structured": {"page_count": page_count},
                    "summary": (
                        f"PDF with {page_count} page{'s' if page_count != 1 else ''}; "
                        "page images available with view_file"
                    ),
                },
                page_truncated or (max_length is not None and raw_text_length > max_length),
            )
        except (OSError, ValueError, pdfium.PdfiumError) as e:
            raise AttachmentParseError(f"Could not read PDF file: {e}") from e

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, MAX_TEXT_LENGTH)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, None)


@runtime_checkable
class FileParser(Protocol):
    """Protocol defining the interface for a file parser."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        """Parse file content and return structured data."""
        ...

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        """Parse the complete file without the normal preview limit."""
        ...


class TextParser:
    """Parser for plain text files."""

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        try:
            return await run_native_parser("attachment_text", file_path, max_length=max_length)
        except (OSError, ValueError) as e:
            raise AttachmentParseError(f"Could not read text file: {e}") from e

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, MAX_TEXT_LENGTH)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, None)


class CSVParser:
    """Parser for CSV files."""

    async def _parse(self, file_path: str, *, full: bool) -> dict[str, Any]:
        try:
            return await run_native_parser("attachment_csv", file_path, full=full)
        except (OSError, ValueError) as e:
            raise AttachmentParseError(f"Could not read CSV file: {e}") from e

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=False)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=True)


class JSONParser:
    """Parser for JSON files."""

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        try:
            return await run_native_parser("attachment_json", file_path, max_length=max_length)
        except (OSError, ValueError, TypeError) as e:
            raise AttachmentParseError(f"Could not read JSON file: {e}") from e

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, MAX_TEXT_LENGTH)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, None)


class DocxParser:
    """Parser for DOCX files."""

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        try:
            from framework.knowledge.sources.docx import read_docx

            raw_text, _ = await read_docx(file_path)
            return preview_full_document({"text": raw_text, "structured": None, "summary": "DOCX document"}, max_length)
        except (OSError, ValueError) as e:
            raise AttachmentParseError(f"Could not read DOCX file: {e}") from e

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, MAX_TEXT_LENGTH)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, None)


class PowerPointParser:
    """Use the KB reader so chat previews and full source reads agree."""

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        from framework.knowledge.sources.pptx import read_powerpoint

        text, metadata = await read_powerpoint(file_path)
        slide_count = metadata["slide_count"]
        return preview_full_document(
            {
                "text": text,
                "structured": metadata,
                "summary": f"PowerPoint with {slide_count} slide{'s' if slide_count != 1 else ''}",
            },
            max_length,
        )

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, MAX_TEXT_LENGTH)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, None)


class ExcelParser:
    """Parser for Excel (XLSX) files."""

    async def _parse(self, file_path: str, *, full: bool) -> dict[str, Any]:
        try:
            if full:
                from framework.knowledge.sources.xlsx import read_excel

                text, metadata = await read_excel(file_path, max_rows=None)
                return {
                    "text": text,
                    "structured": {"sheets": metadata["sheet_names"]},
                    "summary": f"Excel file with {metadata['sheet_count']} sheets",
                }

            text, metadata = await read_native_document("xlsx_preview", file_path)
            return {"text": text, **metadata}
        except (OSError, ValueError) as e:
            raise AttachmentParseError(f"Could not read Excel file: {e}") from e

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=False)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=True)

    async def parse_snapshot(self, file_path: str) -> tuple[dict[str, Any], str]:
        """Extract full evidence and the existing bounded preview from one opened workbook."""
        try:
            full_text, metadata = await read_native_document("xlsx_snapshot", file_path)
            return metadata["preview"], full_text
        except (OSError, ValueError) as e:
            raise AttachmentParseError(f"Could not read Excel file: {e}") from e


class HTMLParser:
    """Parser for HTML files.

    Strips tags via BeautifulSoup so the agent sees plain text; script/style/meta
    nodes are dropped entirely so they never leak into LLM context. The original
    HTML bytes still land in S3 for download; this parser only feeds context.
    """

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        try:
            return await run_native_parser("attachment_html", file_path, max_length=max_length)
        except (OSError, ValueError) as e:
            raise AttachmentParseError(f"Could not read HTML file: {e}") from e

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, MAX_TEXT_LENGTH)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, None)


class ImageParser:
    """Parser for image files with vision analysis."""

    def __init__(self):
        self.vision_analyzer = VisionAnalyzer()

    async def parse(self, file_path: str) -> dict[str, Any]:
        file_name = Path(file_path).name
        try:
            file_size = (await asyncio.to_thread(Path(file_path).stat)).st_size
            image_metadata = await inspect_image_file_async(
                file_path,
                max_file_size=MAX_ATTACHMENT_FILE_SIZE_BYTES,
            )
        except (OSError, TimeoutError, ValueError) as e:
            raise AttachmentParseError(f"Could not decode image file {file_name}") from e

        parsed_data = self._metadata_result(file_name, image_metadata)
        # The attachment policy allows 100 MiB originals, while the vision
        # provider accepts at most 20 MB. Keep larger images stored and
        # readable as metadata-only attachments instead of sending them to the
        # provider or base64-encoding them into a request.
        if file_size > MAX_IMAGE_SIZE:
            return parsed_data

        # A vision provider failure leaves the image readable by its metadata; it is not a parse failure.
        analysis_prompt = (
            "Analyze this image and provide a detailed description, "
            "including any text, objects, or scenes you can identify."
        )
        try:
            vision_summary = await self.vision_analyzer.analyze_image_from_path(file_path, prompt=analysis_prompt)
        except VisionAnalysisError as e:
            logger.warning(
                f"Vision analysis unavailable for {file_name}; keeping image metadata only",
                event="attachment.image.vision_unavailable",
                data={"error_class": type(e.__cause__ or e).__name__},
            )
            return parsed_data

        parsed_data["text"] = vision_summary
        parsed_data["summary"] = f"Image analysis: {vision_summary[:100]}..."
        parsed_data["structured"]["vision_analysis"] = vision_summary
        return parsed_data

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        """Images have no fuller text form than ``parse``, which keeps the vision size limit."""
        return await self.parse(file_path)

    def parse_metadata_only(self, file_path: str, file_name: str) -> dict[str, Any]:
        """Extract only metadata for an image file."""
        try:
            return self._metadata_result(
                file_name,
                inspect_image_file(file_path, max_file_size=MAX_ATTACHMENT_FILE_SIZE_BYTES),
            )
        except (OSError, ValueError) as e:
            raise AttachmentParseError(f"Could not decode image file {file_name}") from e

    async def parse_metadata_only_async(self, file_path: str, file_name: str) -> dict[str, Any]:
        """Inspect upload metadata in the bounded native worker without a provider call."""
        try:
            metadata = await inspect_image_file_async(file_path, max_file_size=MAX_ATTACHMENT_FILE_SIZE_BYTES)
            return self._metadata_result(file_name, metadata)
        except (OSError, ValueError) as exc:
            raise AttachmentParseError(f"Could not decode image file {file_name}") from exc

    @staticmethod
    def _metadata_result(file_name: str, metadata: ImageMetadata) -> dict[str, Any]:
        summary = f"Image: {file_name} ({metadata.width}x{metadata.height}, {metadata.format})"
        return {
            "text": summary,
            "structured": {
                "width": metadata.width,
                "height": metadata.height,
                "format": metadata.format,
            },
            "summary": summary,
        }


class MediaParser:
    """Keep playable binaries out of text context; preserve originals without invented transcripts."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        path = Path(file_path)
        kind = "video" if path.suffix.lower() in {".mp4", ".webm"} else "audio"
        summary = f"{kind.capitalize()} file: {path.name}. Stored for playback; no transcript has been extracted."
        return {"text": summary, "summary": summary, "structured": {"media_type": kind, "transcript_available": False}}

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self.parse(file_path)


# Parser Registry — image parsers share a single instance so they share the
# one VisionAnalyzer (which holds the LLM service handle).
_image_parser = ImageParser()

_text_parser = TextParser()
_media_parser = MediaParser()

PARSER_REGISTRY: dict[FileType, FileParser] = {
    FileType.TXT: _text_parser,
    FileType.MD: _text_parser,
    FileType.VTT: _text_parser,
    FileType.MP4: _media_parser,
    FileType.WEBM: _media_parser,
    FileType.MP3: _media_parser,
    FileType.WAV: _media_parser,
    FileType.OGG: _media_parser,
    FileType.M4A: _media_parser,
    FileType.PDF: PDFParser(),
    FileType.CSV: CSVParser(),
    FileType.DOCX: DocxParser(),
    FileType.XLS: ExcelParser(),
    FileType.PPTX: PowerPointParser(),
    FileType.XLSX: ExcelParser(),
    FileType.JSON: JSONParser(),
    FileType.HTML: HTMLParser(),
    FileType.JPG: _image_parser,
    FileType.JPEG: _image_parser,
    FileType.PNG: _image_parser,
    FileType.WEBP: _image_parser,
}


def get_parser(file_path: str) -> FileParser:
    """Get appropriate parser for a file based on its extension."""
    ext = Path(file_path).suffix.lower()

    if not FileType.is_supported(ext):
        raise ValueError(f"Unsupported file type: {ext}")

    return PARSER_REGISTRY[FileType(ext)]
