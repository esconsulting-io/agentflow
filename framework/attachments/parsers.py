"""
Modular, asynchronous file parsers for different attachment types.

Each parser converts a file into structured text content that can be
injected into LLM context. Parsers follow a common async protocol.
"""

import asyncio
import json
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from bs4 import BeautifulSoup

from framework.attachments.policy import MAX_ATTACHMENT_FILE_SIZE_BYTES
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.utils.timeout_utils import run_with_timeout
from framework.vision.analyzer import VisionAnalyzer
from framework.vision.image_utils import ImageMetadata, inspect_image_file, inspect_image_file_async
from framework.vision.types import MAX_IMAGE_SIZE

logger = get_logger()

# Configuration constants
MAX_PREVIEW_ROWS = 10
MAX_TEXT_LENGTH = 100_000


def _truncate_context_text(text: str, max_length: int | None = MAX_TEXT_LENGTH) -> str:
    if max_length is None or len(text) <= max_length:
        return text
    return text[:max_length] + "\n[... content truncated ...]"


def _mark_preview_truncated(result: dict[str, Any], truncated: bool) -> dict[str, Any]:
    if truncated:
        result["content_preview_truncated"] = True
    return result


def _parse_text_file(file_path: str, max_length: int | None = MAX_TEXT_LENGTH) -> dict[str, Any]:
    path = Path(file_path)
    if max_length is None:
        raw_content = path.read_text(encoding="utf-8")
    else:
        with path.open(encoding="utf-8") as file:
            raw_content = file.read(max_length + 1)
    content = _truncate_context_text(raw_content, max_length)
    word_count = len(content.split())

    return _mark_preview_truncated(
        {
            "text": content,
            "structured": None,
            "summary": f"Text file with {word_count:,} words",
        },
        max_length is not None and len(raw_content) > max_length,
    )


def _parse_json_file(file_path: str, max_length: int | None = MAX_TEXT_LENGTH) -> dict[str, Any]:
    path = Path(file_path)
    if max_length is not None:
        with path.open(encoding="utf-8") as file:
            raw_json = file.read(max_length + 1)
        if len(raw_json) > max_length:
            return _mark_preview_truncated(
                {
                    "text": f"JSON File: {path.name}\n\n{_truncate_context_text(raw_json, max_length)}",
                    "summary": "JSON file (preview truncated)",
                },
                True,
            )
    else:
        raw_json = path.read_text(encoding="utf-8")

    data = json.loads(raw_json)

    formatted_json_text = json.dumps(data, indent=2, ensure_ascii=False)
    formatted_json = _truncate_context_text(formatted_json_text, max_length)
    text = f"JSON File: {path.name}\n\n{formatted_json}"

    return _mark_preview_truncated(
        {"text": text, "summary": "JSON file"},
        max_length is not None and len(formatted_json_text) > max_length,
    )


def _extract_html_title(soup: BeautifulSoup) -> str | None:
    # Python 3.11.15+ treats ``<title>`` as RCDATA per CPython #137836, so the
    # stdlib html.parser hands BeautifulSoup the inner markup as one literal
    # NavigableString. Concatenating children with ``str(c)`` preserves raw
    # nested markup on old and new interpreters, then a second parse outside the
    # title context resolves nested tags uniformly.
    title_tag = soup.find("title")
    if not title_tag:
        return None

    raw_inner = "".join(str(c) for c in title_tag.children)
    inner_soup = BeautifulSoup(raw_inner, "html.parser")
    return " ".join(inner_soup.get_text(separator=" ").split()) or None


def _parse_html_file(file_path: str, max_length: int | None = MAX_TEXT_LENGTH) -> dict[str, Any]:
    path = Path(file_path)
    if max_length is None:
        raw_html = path.read_text(encoding="utf-8")
    else:
        with path.open(encoding="utf-8") as file:
            raw_html = file.read(max_length + 1)

    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "meta", "link", "noscript"]):
        tag.decompose()

    extracted_text = soup.get_text(separator=" ", strip=True)
    text = _truncate_context_text(extracted_text, max_length)
    title = _extract_html_title(soup)

    summary = f"HTML file ({len(raw_html):,} bytes)"
    if title:
        summary = f"{summary}: {title}"

    return _mark_preview_truncated(
        {
            "text": text,
            "structured": {"title": title} if title else None,
            "summary": summary,
        },
        max_length is not None and (len(raw_html) > max_length or len(extracted_text) > max_length),
    )


class PDFParser:
    """PDF parser using PyMuPDF."""

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        try:

            def read_sync() -> tuple[str, int, bool]:
                import fitz  # PyMuPDF

                doc = fitz.open(file_path)
                try:
                    text_parts = []
                    text_length = 0

                    truncated = False
                    for page_num in range(doc.page_count):
                        page = doc.load_page(page_num)
                        page_text = page.get_text()
                        if page_text.strip():
                            text_parts.append(page_text)
                            text_length += len(page_text)
                            if max_length is not None and text_length >= max_length:
                                truncated = page_num < doc.page_count - 1
                                break

                    page_count = doc.page_count
                    return "\n".join(text_parts), page_count, truncated
                finally:
                    doc.close()

            text, page_count, page_truncated = await run_with_timeout(
                read_sync,
                timeout_type="general",
                wrap_errors=False,
            )

            raw_text_length = len(text)
            text = _truncate_context_text(text, max_length)

            return _mark_preview_truncated(
                {
                    "text": text,
                    "structured": {"page_count": page_count},
                    "summary": f"PDF with {page_count} page{'s' if page_count != 1 else ''}",
                },
                page_truncated or (max_length is not None and raw_text_length > max_length),
            )
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing PDF file {file_path}: {e}")
            return {
                "text": f"Error reading PDF file: {str(e)}",
                "structured": None,
                "summary": "Error reading PDF file",
            }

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

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_parse_text_file, file_path)
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing text file {file_path}: {e}")
            return {
                "text": f"Error reading text file: {str(e)}",
                "structured": None,
                "summary": "Error reading text file",
            }

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_parse_text_file, file_path, None)
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing full text file {file_path}: {e}")
            return {
                "text": f"Error reading text file: {str(e)}",
                "structured": None,
                "summary": "Error reading text file",
            }


class CSVParser:
    """Parser for CSV files."""

    async def _parse(self, file_path: str, *, full: bool) -> dict[str, Any]:
        try:

            def read_sync() -> dict[str, Any]:
                import pandas as pd

                if full:
                    return {
                        "text": Path(file_path).read_text(encoding="utf-8"),
                        "structured": None,
                        "summary": "CSV file",
                    }

                df = pd.read_csv(file_path, nrows=MAX_PREVIEW_ROWS + 1)
                schema = {col: str(dtype) for col, dtype in df.dtypes.items()}
                preview_df = df.head(MAX_PREVIEW_ROWS)
                markdown_table = preview_df.to_markdown(index=False, tablefmt="grid")
                text_parts = [
                    f"CSV File: {Path(file_path).name}",
                    f"Preview rows: {len(preview_df):,}, Columns: {len(df.columns)}",
                    "Schema:",
                    *[f"- {col}: {dtype}" for col, dtype in schema.items()],
                    "\nPreview:",
                    markdown_table,
                ]
                text = "\n".join(text_parts)
                return _mark_preview_truncated(
                    {
                        "text": text,
                        "structured": {
                            "schema": schema,
                            "row_count": len(preview_df),
                            "column_count": len(df.columns),
                        },
                        "summary": f"CSV preview with up to {len(preview_df):,} rows, {len(df.columns)} columns",
                    },
                    len(df) > MAX_PREVIEW_ROWS,
                )

            return await run_with_timeout(
                read_sync,
                timeout_type="general",
                wrap_errors=False,
            )
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing CSV file {file_path}: {e}")
            return {
                "text": f"Error reading CSV file: {str(e)}",
                "structured": None,
                "summary": "Error reading CSV file",
            }

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=False)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=True)


class JSONParser:
    """Parser for JSON files."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_parse_json_file, file_path)
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as e:
            logger.error(f"Error parsing JSON file {file_path}: {e}")
            return {
                "text": f"Error reading JSON file: {str(e)}",
                "summary": "Error reading JSON file",
            }

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_parse_json_file, file_path, None)
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as e:
            logger.error(f"Error parsing full JSON file {file_path}: {e}")
            return {
                "text": f"Error reading JSON file: {str(e)}",
                "summary": "Error reading JSON file",
            }


class DocxParser:
    """Parser for DOCX files."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:
            import docx

            doc = docx.Document(file_path)
            raw_text = "\n".join([p.text for p in doc.paragraphs if p.text.strip()])

            text = _truncate_context_text(raw_text)

            return _mark_preview_truncated(
                {
                    "text": text,
                    "structured": None,
                    "summary": f"DOCX with {len(doc.paragraphs)} paragraphs",
                },
                len(raw_text) > MAX_TEXT_LENGTH,
            )
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing DOCX file {file_path}: {e}")
            return {
                "text": f"Error reading DOCX file: {str(e)}",
                "structured": None,
                "summary": "Error reading DOCX file",
            }

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        try:
            import docx

            doc = docx.Document(file_path)
            text = "\n".join([p.text for p in doc.paragraphs if p.text.strip()])

            return {
                "text": text,
                "structured": None,
                "summary": f"DOCX with {len(doc.paragraphs)} paragraphs",
            }
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing full DOCX file {file_path}: {e}")
            return {
                "text": f"Error reading DOCX file: {str(e)}",
                "structured": None,
                "summary": "Error reading DOCX file",
            }


class PowerPointParser:
    """Use the KB reader so chat previews and full source reads agree."""

    async def _parse(self, file_path: str, max_length: int | None) -> dict[str, Any]:
        from framework.knowledge.sources.pptx import read_powerpoint

        text, metadata = await read_powerpoint(file_path)
        slide_count = metadata["slide_count"]
        return _mark_preview_truncated(
            {
                "text": _truncate_context_text(text, max_length),
                "structured": metadata,
                "summary": f"PowerPoint with {slide_count} slide{'s' if slide_count != 1 else ''}",
            },
            max_length is not None and len(text) > max_length,
        )

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, MAX_TEXT_LENGTH)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, None)


class ExcelParser:
    """Parser for Excel (XLSX) files."""

    async def _parse(self, file_path: str, *, full: bool) -> dict[str, Any]:
        try:

            def read_sync() -> dict[str, Any]:
                import pandas as pd

                excel_file = pd.ExcelFile(file_path)
                try:
                    text_parts = [f"Excel File: {Path(file_path).name}"]

                    sheet_names = excel_file.sheet_names if full else excel_file.sheet_names[:3]
                    preview_truncated = not full and len(excel_file.sheet_names) > 3
                    for sheet_name in sheet_names:
                        df = pd.read_excel(
                            excel_file,
                            sheet_name=sheet_name,
                            nrows=None if full else MAX_PREVIEW_ROWS + 1,
                        )
                        text_parts.append(f"\n--- Sheet: {sheet_name} ---")
                        if full:
                            text_parts.append(df.to_string(index=False))
                        else:
                            preview_truncated = preview_truncated or len(df) > MAX_PREVIEW_ROWS
                            text_parts.append(df.head(MAX_PREVIEW_ROWS).to_string(index=False))

                    if not full and len(excel_file.sheet_names) > 3:
                        text_parts.append(f"\n[... {len(excel_file.sheet_names) - 3} more sheets ...]")

                    text = "\n".join(text_parts)

                    return _mark_preview_truncated(
                        {
                            "text": text,
                            "structured": {"sheets": excel_file.sheet_names},
                            "summary": f"Excel file with {len(excel_file.sheet_names)} sheets",
                        },
                        preview_truncated,
                    )
                finally:
                    excel_file.close()

            return await run_with_timeout(
                read_sync,
                timeout_type="general",
                wrap_errors=False,
            )
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing Excel file {file_path}: {e}")
            return {
                "text": f"Error reading Excel file: {str(e)}",
                "structured": None,
                "summary": "Error reading Excel file",
            }

    async def parse(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=False)

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        return await self._parse(file_path, full=True)


class HTMLParser:
    """Parser for HTML files.

    Strips tags via BeautifulSoup so the agent sees plain text; script/style/meta
    nodes are dropped entirely so they never leak into LLM context. The original
    HTML bytes still land in S3 for download; this parser only feeds context.
    """

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_parse_html_file, file_path)
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing HTML file {file_path}: {e}")
            return {
                "text": f"Error reading HTML file: {str(e)}",
                "structured": None,
                "summary": "Error reading HTML file",
            }

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(_parse_html_file, file_path, None)
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing full HTML file {file_path}: {e}")
            return {
                "text": f"Error reading HTML file: {str(e)}",
                "structured": None,
                "summary": "Error reading HTML file",
            }


class ImageParser:
    """Parser for image files with vision analysis."""

    def __init__(self):
        self.vision_analyzer = VisionAnalyzer()

    async def parse(self, file_path: str) -> dict[str, Any]:
        file_name = Path(file_path).name
        try:
            file_size = Path(file_path).stat().st_size
            image_metadata = await inspect_image_file_async(
                file_path,
                max_file_size=MAX_ATTACHMENT_FILE_SIZE_BYTES,
            )
        except (OSError, TimeoutError, ValueError):
            return self._invalid_image_result(file_name)

        parsed_data = self._metadata_result(file_name, image_metadata)
        # The attachment policy allows 100 MiB originals, while the vision
        # provider accepts at most 20 MB. Keep larger images stored and
        # readable as metadata-only attachments instead of sending them to the
        # provider or base64-encoding them into a request.
        if file_size > MAX_IMAGE_SIZE:
            return parsed_data

        # Only attempt vision analysis if VisionAnalyzer is properly configured
        try:
            analysis_prompt = (
                "Analyze this image and provide a detailed description, "
                "including any text, objects, or scenes you can identify."
            )
            vision_summary = await self.vision_analyzer.analyze_image_from_path(file_path, prompt=analysis_prompt)

            if (
                vision_summary
                and "Vision analysis failed" not in vision_summary
                and "unavailable" not in vision_summary
            ):
                parsed_data["text"] = vision_summary
                parsed_data["summary"] = f"Image analysis: {vision_summary[:100]}..."
                parsed_data["structured"]["vision_analysis"] = vision_summary
        except (OSError, ValueError) as e:
            logger.debug(f"Vision analysis skipped for {file_name}: {e}")

        return parsed_data

    async def parse_full(self, file_path: str) -> dict[str, Any]:
        """Return lossless text where possible without bypassing vision limits."""
        return await self.parse(file_path)

    def parse_metadata_only(self, file_path: str, file_name: str) -> dict[str, Any]:
        """Extract only metadata for an image file."""
        try:
            return self._metadata_result(
                file_name,
                inspect_image_file(file_path, max_file_size=MAX_ATTACHMENT_FILE_SIZE_BYTES),
            )
        except (OSError, ValueError):
            return self._invalid_image_result(file_name)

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

    @staticmethod
    def _invalid_image_result(file_name: str) -> dict[str, Any]:
        logger.warning(f"Could not safely decode image attachment {file_name}")
        return {
            "text": f"Error reading image file: {file_name}",
            "structured": None,
            "summary": "Error reading image file",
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
