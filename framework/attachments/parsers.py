"""
Modular, asynchronous file parsers for different attachment types.

Each parser converts a file into structured text content that can be
injected into LLM context. Parsers follow a common async protocol.
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from bs4 import BeautifulSoup

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.utils.timeout_utils import run_with_timeout
from framework.vision.analyzer import VisionAnalyzer

logger = get_logger()

# Configuration constants
MAX_PREVIEW_ROWS = 10
MAX_TEXT_LENGTH = 100_000


def _truncate_context_text(text: str) -> str:
    if len(text) <= MAX_TEXT_LENGTH:
        return text
    return text[:MAX_TEXT_LENGTH] + "\n[... content truncated ...]"


def _parse_text_file(file_path: str) -> dict[str, Any]:
    content = _truncate_context_text(Path(file_path).read_text(encoding="utf-8"))
    word_count = len(content.split())

    return {
        "text": content,
        "structured": None,
        "summary": f"Text file with {word_count:,} words",
    }


def _parse_json_file(file_path: str) -> dict[str, Any]:
    data = json.loads(Path(file_path).read_text(encoding="utf-8"))

    formatted_json = _truncate_context_text(json.dumps(data, indent=2, ensure_ascii=False))
    text = f"JSON File: {os.path.basename(file_path)}\n\n{formatted_json}"

    return {"text": text, "summary": "JSON file"}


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


def _parse_html_file(file_path: str) -> dict[str, Any]:
    raw_html = Path(file_path).read_text(encoding="utf-8")

    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "meta", "link", "noscript"]):
        tag.decompose()

    text = _truncate_context_text(soup.get_text(separator=" ", strip=True))
    title = _extract_html_title(soup)

    summary = f"HTML file ({len(raw_html):,} bytes)"
    if title:
        summary = f"{summary}: {title}"

    return {
        "text": text,
        "structured": {"title": title} if title else None,
        "summary": summary,
    }


class PDFParser:
    """PDF parser using PyMuPDF."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:

            def read_sync() -> tuple[str, int]:
                import fitz  # PyMuPDF

                doc = fitz.open(file_path)
                text_parts = []

                for page_num in range(doc.page_count):
                    page = doc.load_page(page_num)
                    page_text = page.get_text()
                    if page_text.strip():
                        text_parts.append(page_text)

                page_count = doc.page_count
                doc.close()
                return "\n".join(text_parts), page_count

            text, page_count = await run_with_timeout(
                read_sync,
                timeout_type="general",
                wrap_errors=False,
            )

            text = _truncate_context_text(text)

            return {
                "text": text,
                "structured": {"page_count": page_count},
                "summary": f"PDF with {page_count} page{'s' if page_count != 1 else ''}",
            }
        except ImportError:
            filename = os.path.basename(file_path)
            message = (
                f"PDF file '{filename}' detected, but PyMuPDF is not installed. "
                "Sync dependencies with `uv sync --locked`."
            )
            return {
                "text": message,
                "structured": {"filename": filename},
                "summary": f"PDF file: {filename} (parsing unavailable)",
            }
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing PDF file {file_path}: {e}")
            return {
                "text": f"Error reading PDF file: {str(e)}",
                "structured": None,
                "summary": "Error reading PDF file",
            }


@runtime_checkable
class FileParser(Protocol):
    """Protocol defining the interface for a file parser."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        """Parse file content and return structured data."""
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


class CSVParser:
    """Parser for CSV files."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:

            def read_sync() -> dict[str, Any]:
                import pandas as pd

                df = pd.read_csv(file_path)
                schema = {col: str(dtype) for col, dtype in df.dtypes.items()}
                preview_df = df.head(MAX_PREVIEW_ROWS)
                markdown_table = preview_df.to_markdown(index=False, tablefmt="grid")

                text_parts = [
                    f"CSV File: {os.path.basename(file_path)}",
                    f"Rows: {len(df):,}, Columns: {len(df.columns)}",
                    "Schema:",
                    *[f"- {col}: {dtype}" for col, dtype in schema.items()],
                    "\nPreview:",
                    markdown_table,
                ]

                text = "\n".join(text_parts)

                return {
                    "text": text,
                    "structured": {
                        "schema": schema,
                        "row_count": len(df),
                        "column_count": len(df.columns),
                    },
                    "summary": f"CSV with {len(df):,} rows, {len(df.columns)} columns",
                }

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


class DocxParser:
    """Parser for DOCX files."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:
            import docx

            doc = docx.Document(file_path)
            text = "\n".join([p.text for p in doc.paragraphs if p.text.strip()])

            text = _truncate_context_text(text)

            return {
                "text": text,
                "structured": {"paragraph_count": len(doc.paragraphs)},
                "summary": f"DOCX with {len(doc.paragraphs)} paragraphs",
            }
        except (OSError, ValueError) as e:
            logger.error(f"Error parsing DOCX file {file_path}: {e}")
            return {
                "text": f"Error reading DOCX file: {str(e)}",
                "structured": None,
                "summary": "Error reading DOCX file",
            }


class ExcelParser:
    """Parser for Excel (XLSX) files."""

    async def parse(self, file_path: str) -> dict[str, Any]:
        try:

            def read_sync() -> dict[str, Any]:
                import pandas as pd

                excel_file = pd.ExcelFile(file_path)
                text_parts = [f"Excel File: {os.path.basename(file_path)}"]

                for sheet_name in excel_file.sheet_names[:3]:  # Limit to 3 sheets
                    df = pd.read_excel(excel_file, sheet_name=sheet_name)
                    text_parts.append(f"\n--- Sheet: {sheet_name} ---")
                    text_parts.append(df.head(MAX_PREVIEW_ROWS).to_string())

                if len(excel_file.sheet_names) > 3:
                    text_parts.append(f"\n[... {len(excel_file.sheet_names) - 3} more sheets ...]")

                text = "\n".join(text_parts)

                return {
                    "text": text,
                    "structured": {"sheets": excel_file.sheet_names},
                    "summary": f"Excel file with {len(excel_file.sheet_names)} sheets",
                }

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


class ImageParser:
    """Parser for image files with vision analysis."""

    def __init__(self):
        self.vision_analyzer = VisionAnalyzer()

    async def parse(self, file_path: str) -> dict[str, Any]:
        file_name = os.path.basename(file_path)
        parsed_data = self.parse_metadata_only(file_path, file_name)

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

    def parse_metadata_only(self, file_path: str, file_name: str) -> dict[str, Any]:
        """Extract only metadata for an image file."""
        try:
            from PIL import Image

            with Image.open(file_path) as img:
                width, height = img.size
                format_name = img.format or "unknown"
                summary = f"Image: {file_name} ({width}x{height}, {format_name})"
                return {
                    "text": summary,
                    "structured": {
                        "width": width,
                        "height": height,
                        "format": format_name,
                    },
                    "summary": summary,
                }
        except (OSError, ValueError) as e:
            logger.warning(f"Could not read image metadata for {file_name}: {e}")
            summary = f"Image: {file_name}"
            return {"text": summary, "structured": {}, "summary": summary}


# Parser Registry — image parsers share a single instance so they share the
# one VisionAnalyzer (which holds the LLM service handle).
_image_parser = ImageParser()

_text_parser = TextParser()

PARSER_REGISTRY: dict[FileType, FileParser] = {
    FileType.TXT: _text_parser,
    FileType.MD: _text_parser,
    FileType.PDF: PDFParser(),
    FileType.CSV: CSVParser(),
    FileType.DOCX: DocxParser(),
    FileType.XLS: ExcelParser(),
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
