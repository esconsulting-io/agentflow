# pyright: reportOptionalMemberAccess=false, reportArgumentType=false
"""
Document metadata extraction.

Extracts document-level metadata (title, author, headers, embedded creation and
modification dates, content statistics) from a file and its full extracted
text, once per document.

The parser worker imports this module for every document, so it loads at import
only what reading any document needs. The parser launcher, the settings behind
it and the HTML parser load where they are used.
"""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
import json
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from agentflow_core.content_frontmatter import parse_frontmatter_text
from agentflow_core.document_parsing.office_package import OfficePackageError
from agentflow_core.knowledge.utils import get_document_type_from_extension, parse_chunk_timestamp
from agentflow_core.utils import pdf_pages

if TYPE_CHECKING:
    from bs4 import BeautifulSoup


class MetadataType(str, Enum):
    """Types of metadata that can be extracted."""

    BASIC = "basic"  # File-level metadata (name, size, type, etc.)
    STRUCTURAL = "structural"  # Document structure (headers, sections, etc.)
    CONTENT = "content"  # Content stats (word/char counts, readability)
    TEMPORAL = "temporal"  # Time-based metadata (creation, modification, etc.)
    SEMANTIC = "semantic"  # Semantic understanding (entities, concepts, etc.)


@dataclass
class DocumentMetadata:
    """Comprehensive document metadata container."""

    # Basic file metadata
    file_name: str
    file_path: str
    file_type: str
    file_size: int
    file_extension: str

    # Temporal metadata
    created_date: datetime | None = None
    modified_date: datetime | None = None

    # Document structure
    title: str | None = None
    headers: list[str] | None = None
    sections: list[dict[str, Any]] | None = None
    page_count: int | None = None

    # Content characteristics
    language: str | None = None
    word_count: int | None = None
    character_count: int | None = None

    # Document-specific metadata
    author: str | None = None
    subject: str | None = None
    keywords: list[str] | None = None
    summary: str | None = None

    # Processing metadata
    extraction_method: str = "basic"
    extraction_timestamp: datetime | None = None
    chunk_metadata: dict[str, Any] | None = None

    def __post_init__(self):
        if self.headers is None:
            self.headers = []
        if self.sections is None:
            self.sections = []
        if self.keywords is None:
            self.keywords = []
        if self.extraction_timestamp is None:
            self.extraction_timestamp = datetime.now(timezone.utc)
        if self.chunk_metadata is None:
            self.chunk_metadata = {}


_DOCUMENT_DATE_FIELDS = frozenset({"created_date", "modified_date"})


def _read_text_utf8_or_latin1(file_path: str) -> str:
    try:
        with open(file_path, encoding="utf-8") as f:
            return f.read()
    except UnicodeDecodeError:
        # Try with different encoding
        with open(file_path, encoding="latin-1") as f:
            return f.read()


def _utc_document_date(field: str, value: Any) -> datetime:
    """Return a document date as an aware UTC datetime.

    A datetime without an offset is UTC: OOXML core properties are UTC by
    specification, and a PDF date without an offset records no zone. A bare
    date (YAML front matter) is midnight UTC; a string is read as ISO 8601.
    """
    if isinstance(value, str):
        return parse_chunk_timestamp(value).astimezone(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    raise ValueError(f"Document {field} must be a date, datetime or ISO 8601 string, got {type(value).__name__}")


_PDF_DATE_RE = re.compile(
    r"^D:(?P<year>\d{4})(?P<month>\d{2})?(?P<day>\d{2})?(?P<hour>\d{2})?(?P<minute>\d{2})?(?P<second>\d{2})?"
    r"(?P<tz>Z|[+-]\d{2}'?\d{2}'?)?"
)


def _parse_pdf_date(value: str) -> datetime | None:
    """Parse a PDF date string (ISO 32000 ``D:YYYYMMDDHHmmSSOHH'mm``); unset or unparseable dates are ``None``.

    The date is document-supplied metadata, so a malformed value means the
    document records no usable date, not that ingestion should fail.
    """
    match = _PDF_DATE_RE.match(value)
    if match is None:
        return None
    parts = match.groupdict()
    tz = parts["tz"]
    try:
        tzinfo = None
        if tz == "Z":
            tzinfo = timezone.utc
        elif tz:
            digits = tz[1:].replace("'", "")
            offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))
            tzinfo = timezone(offset if tz[0] == "+" else -offset)
        return datetime(
            int(parts["year"]),
            int(parts["month"] or 1),
            int(parts["day"] or 1),
            int(parts["hour"] or 0),
            int(parts["minute"] or 0),
            int(parts["second"] or 0),
            tzinfo=tzinfo,
        )
    except ValueError:
        return None


class MetadataExtractor:
    """Enhanced metadata extractor using multiple strategies."""

    def __init__(self):
        self.extraction_methods = {
            ".pdf": self._extract_pdf_metadata,
            ".docx": self._extract_docx_metadata,
            ".pptx": self._extract_pptx_metadata,
            ".md": self._extract_markdown_metadata,
            ".html": self._extract_html_metadata,
            ".txt": self._extract_text_metadata,
            ".json": self._extract_json_metadata,
        }

    async def extract_metadata(
        self,
        file_path: str,
        content: str = None,
        extraction_types: list[MetadataType] = None,
    ) -> DocumentMetadata:
        """
        Extract comprehensive metadata from a document.

        Args:
            file_path: Path to the document
            content: Document content (if already loaded)
            extraction_types: Types of metadata to extract

        Returns:
            DocumentMetadata object with extracted information
        """
        if extraction_types is None:
            extraction_types = [
                MetadataType.BASIC,
                MetadataType.STRUCTURAL,
                MetadataType.CONTENT,
            ]

        metadata = self._extract_basic_metadata(file_path)

        if content is None:
            content = await self._load_content(file_path)

        file_ext = Path(file_path).suffix.lower()
        if file_ext in self.extraction_methods:
            enhanced_metadata = await self.extraction_methods[file_ext](file_path, content)
            metadata = self._merge_metadata(metadata, enhanced_metadata)

        if MetadataType.CONTENT in extraction_types:
            content_metadata = self._extract_content_metadata(content)
            metadata = self._merge_metadata(metadata, content_metadata)

        if MetadataType.STRUCTURAL in extraction_types:
            structural_metadata = self._extract_structural_metadata(content, file_ext)
            if file_ext == ".pdf":
                # Generated page markers look like headings but are not PDF titles.
                structural_metadata.pop("title", None)
            metadata = self._merge_metadata(metadata, structural_metadata)

        return metadata

    def _extract_basic_metadata(self, file_path: str) -> DocumentMetadata:
        """Extract file-level metadata.

        Dates are left unset here: the file on disk is a staging copy whose
        timestamps record when it was downloaded, not when the document was
        written. Format extractors fill dates the document itself records.
        """
        path = Path(file_path)

        return DocumentMetadata(
            file_name=path.name,
            file_path=str(path.absolute()),
            file_type=get_document_type_from_extension(file_path),
            file_size=path.stat().st_size,
            file_extension=path.suffix.lower(),
            extraction_method="basic",
        )

    async def _load_content(self, file_path: str) -> str:
        """Load document content."""
        return await asyncio.to_thread(_read_text_utf8_or_latin1, file_path)

    def _extract_content_metadata(self, content: str) -> dict[str, Any]:
        """Extract content-based metadata."""
        return {
            "word_count": len(content.split()),
            "character_count": len(content),
        }

    def _extract_structural_metadata(self, content: str, file_ext: str) -> dict[str, Any]:
        """Extract structural metadata based on document type."""
        if file_ext == ".md":
            return self._extract_markdown_structure(content)
        elif file_ext == ".html":
            from bs4 import (  # noqa: PLC0415  # LAYER-1[parser-worker]: only HTML documents need the HTML parser
                BeautifulSoup,
            )

            return self._extract_html_structure(BeautifulSoup(content, "html.parser"))
        else:
            return self._extract_generic_structure(content)

    def _extract_markdown_structure(self, content: str) -> dict[str, Any]:
        """Extract structure from Markdown content."""
        headers = []
        sections = []

        # Extract headers using regex
        header_pattern = r"^(#{1,6})\s+(.+)$"
        current_section = None
        section_content = []

        for line in content.split("\n"):
            match = re.match(header_pattern, line, re.MULTILINE)
            if match:
                # Save previous section
                if current_section:
                    sections.append(
                        {
                            "title": current_section,
                            "level": (len(current_section.split("#")[1]) if "#" in current_section else 1),
                            "content": "\n".join(section_content).strip(),
                            "word_count": len(" ".join(section_content).split()),
                        }
                    )

                # Start new section
                level = len(match.group(1))
                title = match.group(2).strip()
                headers.append(f"{'#' * level} {title}")
                current_section = title
                section_content = []
            else:
                if line.strip():
                    section_content.append(line)

        # Add final section
        if current_section and section_content:
            sections.append(
                {
                    "title": current_section,
                    "level": 1,
                    "content": "\n".join(section_content).strip(),
                    "word_count": len(" ".join(section_content).split()),
                }
            )

        return {
            "headers": headers,
            "sections": sections,
            "title": headers[0].replace("#", "").strip() if headers else None,
        }

    def _extract_html_structure(self, soup: "BeautifulSoup") -> dict[str, Any]:
        """Extract structure from a parsed HTML soup."""
        title_tag = soup.find("title")
        title = title_tag.get_text().strip() if title_tag else None

        headers = []
        for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
            level = int(tag.name[1])
            text = tag.get_text().strip()
            if text:
                headers.append(f"{'#' * level} {text}")

        return {
            "title": title,
            "headers": headers,
            "sections": [],
        }

    def _extract_generic_structure(self, content: str) -> dict[str, Any]:
        """Extract basic structure from plain text."""
        lines = content.split("\n")

        # Try to identify potential headers (short lines, maybe capitalized)
        potential_headers = []
        for line in lines:
            line = line.strip()
            if line and len(line) < 100 and (line.isupper() or line.istitle()):
                potential_headers.append(line)

        return {
            "headers": potential_headers[:10],  # Limit to first 10
            "sections": [],
            "title": potential_headers[0] if potential_headers else None,
        }

    async def _extract_pdf_metadata(self, file_path: str, _content: str) -> dict[str, Any]:
        """Extract PDF-specific metadata."""

        def read_sync() -> tuple[int, dict[str, str]]:
            with pdf_pages.open_pdf(file_path) as doc:
                return len(doc), doc.get_metadata_dict(skip_empty=False)

        page_count, metadata = await asyncio.to_thread(read_sync)

        return {
            "page_count": page_count,
            "title": metadata["Title"],
            "author": metadata["Author"],
            "subject": metadata["Subject"],
            "keywords": metadata["Keywords"].split(",") if metadata["Keywords"] else [],
            "created_date": _parse_pdf_date(metadata["CreationDate"]),
            "modified_date": _parse_pdf_date(metadata["ModDate"]),
            "extraction_method": "pypdfium2",
        }

    async def _extract_docx_metadata(self, file_path: str, _content: str) -> dict[str, Any]:
        """Extract DOCX-specific metadata."""
        import docx  # noqa: PLC0415  # LAYER-1[optional-sdk]: docx is a heavy dependency, loaded on first use

        doc = docx.Document(file_path)

        props = doc.core_properties

        enhanced = {
            "title": props.title,
            "author": props.author,
            "subject": props.subject,
            "keywords": props.keywords.split(",") if props.keywords else [],
            "created_date": props.created,
            "modified_date": props.modified,
            "extraction_method": "python-docx",
        }

        headers = []
        for para in doc.paragraphs:
            style = para.style
            if style is not None and style.name is not None and style.name.startswith("Heading"):
                headers.append(para.text.strip())

        enhanced["headers"] = headers
        enhanced["title"] = enhanced["title"] or (headers[0] if headers else None)

        return enhanced

    async def _extract_pptx_metadata(self, file_path: str, _content: str) -> dict[str, Any]:
        """Extract PPTX core properties, including the dates the deck records."""
        from pptx import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: pptx is a heavy dependency, loaded on first use
            Presentation,
        )

        props = Presentation(file_path).core_properties
        return {
            "title": props.title or None,
            "author": props.author or None,
            "subject": props.subject or None,
            "keywords": props.keywords.split(",") if props.keywords else [],
            "created_date": props.created,
            "modified_date": props.modified,
            "extraction_method": "python-pptx",
        }

    async def _extract_markdown_metadata(self, file_path: str, content: str) -> dict[str, Any]:
        """Extract Markdown-specific metadata."""
        frontmatter = {}
        opening = re.match(r"\A\ufeff?---\r?\n", content)
        if opening is not None and re.search(r"(?m)^---\r?$", content[opening.end() :]):
            frontmatter, _ = parse_frontmatter_text(content, source_name=file_path)

        # Extract structure
        structure = self._extract_markdown_structure(content)

        return {**frontmatter, **structure, "extraction_method": "markdown_parser"}

    async def _extract_html_metadata(self, _file_path: str, content: str) -> dict[str, Any]:
        """Extract HTML-specific metadata."""
        from bs4 import (  # noqa: PLC0415  # LAYER-1[parser-worker]: only HTML documents need the HTML parser
            BeautifulSoup,
        )

        # One parse drives both structure and meta-tag extraction.
        soup = BeautifulSoup(content, "html.parser")
        structure = self._extract_html_structure(soup)

        # BeautifulSoup handles attribute order, quoting, and HTML entity
        # decoding for us when reading the meta tags below.
        meta_data: dict[str, str] = {}
        for name in ("description", "keywords", "author"):
            tag = soup.find("meta", attrs={"name": lambda value, target=name: bool(value) and value.lower() == target})
            if tag is None:
                continue
            value = tag.get("content")
            if value is not None:
                meta_data[name] = value

        return {**structure, **meta_data, "extraction_method": "html_parser"}

    async def _extract_text_metadata(self, _file_path: str, content: str) -> dict[str, Any]:
        """Extract plain text metadata."""
        return {
            **self._extract_generic_structure(content),
            "extraction_method": "text_parser",
        }

    async def _extract_json_metadata(self, file_path: str, content: str) -> dict[str, Any]:
        """Extract JSON-specific metadata."""

        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            from agentflow_core.knowledge_errors import (  # noqa: PLC0415  # LAYER-1[parser-worker]: loads settings and logging, for a failure only
                ChunkingError,
            )

            raise ChunkingError(f"'{Path(file_path).name}' is not valid JSON: {exc}", document_path=file_path) from exc

        def count_structure(obj, depth=0):
            if isinstance(obj, dict):
                return {
                    "type": "object",
                    "keys": list(obj.keys())[:10],
                    "depth": depth,
                    "size": len(obj),
                }
            elif isinstance(obj, list):
                return {
                    "type": "array",
                    "length": len(obj),
                    "depth": depth,
                    "sample_types": list({type(item).__name__ for item in obj[:5]}),
                }
            else:
                return {"type": type(obj).__name__, "depth": depth}

        structure_info = count_structure(data)

        return {
            "json_structure": structure_info,
            "extraction_method": "json_parser",
        }

    def _merge_metadata(self, base: DocumentMetadata, additional: dict[str, Any]) -> DocumentMetadata:
        """Merge additional metadata into base metadata; document dates become UTC-aware datetimes."""
        for key, value in additional.items():
            if hasattr(base, key) and value is not None:
                if key in _DOCUMENT_DATE_FIELDS:
                    value = _utc_document_date(key, value)
                setattr(base, key, value)
        return base


# Global instance for easy access
metadata_extractor = MetadataExtractor()


async def extract_document_metadata(file_path: str, content: str) -> DocumentMetadata:
    """Core ingestion's killable metadata reader; retain the standalone extractor API."""
    from agentflow_core.document_parsing.native_parser import (  # noqa: PLC0415  # LAYER-1[parser-worker]: the worker imports this module and never launches a parser
        NativeDocumentParseError,
        run_native_parser,
    )
    from agentflow_core.knowledge_errors import (  # noqa: PLC0415  # LAYER-1[parser-worker]: loads settings and logging, which the worker does not need
        ChunkingError,
    )

    try:
        result = await run_native_parser("document_metadata", file_path, content=content)
    except (NativeDocumentParseError, OfficePackageError) as exc:
        raise ChunkingError(
            "Document metadata extraction failed. Check the file and retry.", document_path=file_path
        ) from exc
    return DocumentMetadata(**result)
