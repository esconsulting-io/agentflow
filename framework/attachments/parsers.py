"""
Modular, asynchronous file parsers for different attachment types.

Each parser converts a file into structured text content that can be
injected into LLM context. Parsers follow a common async protocol.
"""

import asyncio
import io
import json
from pathlib import Path
import re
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

# Byte-domain twin of ``MAX_TEXT_LENGTH``. ``TextParser``, ``JSONParser``, and
# ``HTMLParser`` bound a preview by reading at most ``max_length`` characters
# before doing any work. The tabular parsers cannot express that bound in rows:
# a file with no row boundary is a single row of whatever size it happens to
# be, so a row limit reads all of it. They bound the read in bytes instead.
MAX_PREVIEW_BYTES = MAX_TEXT_LENGTH

# Rendered width of one preview cell. Table rendering pads every line to the
# widest cell in its column, so a single wide cell inflates the whole table by
# roughly its own width times the row count.
MAX_PREVIEW_CELL_CHARS = 200

# Columns pulled into a spreadsheet preview. Rows are bounded by
# ``MAX_PREVIEW_ROWS``; a worksheet is bounded in the other dimension too so a
# small, highly compressible workbook cannot materialize a frame orders of
# magnitude larger than the upload it came from.
MAX_PREVIEW_COLUMNS = 50


def _truncate_context_text(text: str, max_length: int | None = MAX_TEXT_LENGTH) -> str:
    if max_length is None or len(text) <= max_length:
        return text
    return text[:max_length] + "\n[... content truncated ...]"


def _mark_preview_truncated(result: dict[str, Any], truncated: bool) -> dict[str, Any]:
    if truncated:
        result["content_preview_truncated"] = True
    return result


def _truncate_preview_cell(value: Any) -> Any:
    """Bound one rendered cell so a wide value cannot inflate an entire table."""
    if not isinstance(value, str) or len(value) <= MAX_PREVIEW_CELL_CHARS:
        return value
    return value[:MAX_PREVIEW_CELL_CHARS] + "[...]"


def _preview_display_frame(frame: Any) -> Any:
    """Return ``frame`` with every rendered value and header bounded in width.

    Only the rendering is bounded; the caller keeps the original frame for the
    schema and the counts it reports.
    """
    display_frame = frame.map(_truncate_preview_cell)
    display_frame.columns = [_truncate_preview_cell(str(column)) for column in frame.columns]
    return display_frame


def _drop_partial_utf8_tail(chunk: bytes) -> bytes:
    """Trim a trailing character that the byte bound cut in half."""
    for offset in range(1, min(4, len(chunk)) + 1):
        byte = chunk[-offset]
        if byte < 0x80:  # ASCII: the tail is already a complete character
            return chunk
        if byte >= 0xC0:  # Lead byte: keep it only when its whole character fits
            expected_length = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return chunk if expected_length == offset else chunk[:-offset]
    return chunk


_CSV_QUOTE = b'"'
_CSV_QUOTE_OR_NEWLINE = re.compile(rb'["\n]')


def _last_csv_record_end(chunk: bytes) -> tuple[int | None, bool]:
    """Return the offset of the last newline outside quotes, and whether ``chunk`` ends inside quotes.

    An escaped quote (``""``) toggles the quote state twice, so counting every
    quote byte tracks RFC 4180 quoting exactly.
    """
    inside_quotes = False
    record_end: int | None = None
    for match in _CSV_QUOTE_OR_NEWLINE.finditer(chunk):
        if match.group() == _CSV_QUOTE:
            inside_quotes = not inside_quotes
        elif not inside_quotes:
            record_end = match.start()
    return record_end, inside_quotes


def _read_bounded_preview_chunk(file_path: str) -> tuple[bytes, bool]:
    """Read at most ``MAX_PREVIEW_BYTES`` of ``file_path``, ending on a CSV record boundary.

    Returns the chunk and whether the file was cut short by the byte bound.
    """
    with open(file_path, "rb") as handle:
        chunk = handle.read(MAX_PREVIEW_BYTES + 1)

    if len(chunk) <= MAX_PREVIEW_BYTES:
        return chunk, False

    chunk = chunk[:MAX_PREVIEW_BYTES]
    # A byte cut lands mid-record, so drop the trailing partial record and the
    # last row is never silently malformed. A record ends at a newline outside
    # quotes: a quoted field may itself contain newlines, and cutting at one of
    # those leaves an unterminated quote pandas refuses to parse.
    record_end, cut_inside_quotes = _last_csv_record_end(chunk)
    if record_end is not None:
        return chunk[:record_end], True
    # No record boundary inside the budget: keep the chunk as the single row it
    # is, shed a split multi-byte character, and terminate the quoted field the
    # cut landed in so the row still parses.
    chunk = _drop_partial_utf8_tail(chunk)
    if cut_inside_quotes:
        chunk += _CSV_QUOTE
    return chunk, True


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

                chunk, truncated_by_bytes = _read_bounded_preview_chunk(file_path)
                df = pd.read_csv(io.BytesIO(chunk), nrows=MAX_PREVIEW_ROWS + 1)
                schema = {col: str(dtype) for col, dtype in df.dtypes.items()}
                preview_df = df.head(MAX_PREVIEW_ROWS)
                markdown_table = _preview_display_frame(preview_df).to_markdown(index=False, tablefmt="grid")
                text_parts = [
                    f"CSV File: {Path(file_path).name}",
                    f"Preview rows: {len(preview_df):,}, Columns: {len(df.columns)}",
                    "Schema:",
                    *[f"- {_truncate_preview_cell(str(col))}: {dtype}" for col, dtype in schema.items()],
                    "\nPreview:",
                    markdown_table,
                ]
                raw_text = "\n".join(text_parts)
                text = _truncate_context_text(raw_text)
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
                    truncated_by_bytes or len(df) > MAX_PREVIEW_ROWS or len(raw_text) > MAX_TEXT_LENGTH,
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
                        if full:
                            df = pd.read_excel(excel_file, sheet_name=sheet_name, nrows=None)
                            text_parts.append(f"\n--- Sheet: {sheet_name} ---")
                            text_parts.append(df.to_string(index=False))
                            continue

                        # Read the header alone first so the column budget is known
                        # before any cell values are materialized. ``usecols``
                        # rejects out-of-bounds indices, so it is only narrowed to
                        # what the sheet actually has.
                        header = pd.read_excel(excel_file, sheet_name=sheet_name, nrows=0)
                        column_budget = min(len(header.columns), MAX_PREVIEW_COLUMNS)
                        df = pd.read_excel(
                            excel_file,
                            sheet_name=sheet_name,
                            nrows=MAX_PREVIEW_ROWS + 1,
                            usecols=range(column_budget) if column_budget else None,
                        )
                        preview_truncated = (
                            preview_truncated or len(df) > MAX_PREVIEW_ROWS or len(header.columns) > MAX_PREVIEW_COLUMNS
                        )
                        text_parts.append(f"\n--- Sheet: {sheet_name} ---")
                        text_parts.append(_preview_display_frame(df.head(MAX_PREVIEW_ROWS)).to_string(index=False))
                        if len(header.columns) > MAX_PREVIEW_COLUMNS:
                            text_parts.append(f"[... {len(header.columns) - MAX_PREVIEW_COLUMNS} more columns ...]")

                    if not full and len(excel_file.sheet_names) > 3:
                        text_parts.append(f"\n[... {len(excel_file.sheet_names) - 3} more sheets ...]")

                    raw_text = "\n".join(text_parts)
                    text = raw_text if full else _truncate_context_text(raw_text)

                    return _mark_preview_truncated(
                        {
                            "text": text,
                            "structured": {"sheets": excel_file.sheet_names},
                            "summary": f"Excel file with {len(excel_file.sheet_names)} sheets",
                        },
                        preview_truncated or (not full and len(raw_text) > MAX_TEXT_LENGTH),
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
