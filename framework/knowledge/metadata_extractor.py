"""
Enhanced Document Metadata Extractor

This module provides comprehensive metadata extraction capabilities for documents,
leveraging both Sycamore and LangChain for rich document understanding.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from framework.knowledge.utils import get_document_type_from_extension

# Core imports
from framework.logging.enhanced_logger import get_logger

# Optional imports for enhanced metadata extraction
try:
    from langchain.text_splitter import MarkdownHeaderTextSplitter

    # Migrate to community loader per deprecation
    from langchain_community.document_loaders import UnstructuredPDFLoader

    LANGCHAIN_AVAILABLE = True
except ImportError:
    LANGCHAIN_AVAILABLE = False

logger = get_logger()


class MetadataType(str, Enum):
    """Types of metadata that can be extracted."""

    BASIC = "basic"  # File-level metadata (name, size, type, etc.)
    STRUCTURAL = "structural"  # Document structure (headers, sections, etc.)
    CONTENT = "content"  # Content analysis (language, topics, etc.)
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
    accessed_date: datetime | None = None

    # Document structure
    title: str | None = None
    headers: list[str] = None
    sections: list[dict[str, Any]] = None
    page_count: int | None = None
    paragraph_count: int | None = None

    # Content characteristics
    language: str | None = None
    word_count: int | None = None
    character_count: int | None = None
    readability_score: float | None = None

    # Document-specific metadata
    author: str | None = None
    subject: str | None = None
    keywords: list[str] = None
    summary: str | None = None

    # Processing metadata
    extraction_method: str = "basic"
    extraction_timestamp: datetime = None
    chunk_metadata: dict[str, Any] = None

    def __post_init__(self):
        if self.headers is None:
            self.headers = []
        if self.sections is None:
            self.sections = []
        if self.keywords is None:
            self.keywords = []
        if self.extraction_timestamp is None:
            self.extraction_timestamp = datetime.now()
        if self.chunk_metadata is None:
            self.chunk_metadata = {}


class MetadataExtractor:
    """Enhanced metadata extractor using multiple strategies."""

    def __init__(self):
        self.extraction_methods = {
            ".pdf": self._extract_pdf_metadata,
            ".docx": self._extract_docx_metadata,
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
        use_llm: bool = False,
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

        try:
            # Start with basic file metadata
            metadata = self._extract_basic_metadata(file_path)

            # Load content if not provided
            if content is None:
                content = await self._load_content(file_path)

            # Extract file-type specific metadata
            file_ext = Path(file_path).suffix.lower()
            if file_ext in self.extraction_methods:
                enhanced_metadata = await self.extraction_methods[file_ext](
                    file_path, content
                )
                metadata = self._merge_metadata(metadata, enhanced_metadata)

            # Extract content-based metadata if requested
            if MetadataType.CONTENT in extraction_types:
                content_metadata = self._extract_content_metadata(content)
                metadata = self._merge_metadata(metadata, content_metadata)

            # Extract structural metadata if requested
            if MetadataType.STRUCTURAL in extraction_types:
                structural_metadata = self._extract_structural_metadata(
                    content, file_ext
                )
                metadata = self._merge_metadata(metadata, structural_metadata)

            # Optional: LLM-driven semantic enrichment (summary, topics)
            if use_llm:
                try:
                    # Defer import to avoid hard dependency if service is not available
                    from framework.llm.llm_service import LLMService
                    from framework.services import ServiceRegistry

                    llm_service = ServiceRegistry.get("llm_service", LLMService)

                    # Build a concise prompt using a small model for cost efficiency
                    prompt = (
                        "You are helping to catalog a document.\n"
                        "Given the document content below, provide: \n"
                        "1) A 1-3 sentence summary (concise, factual).\n"
                        "2) 5-10 key topics as a comma-separated list.\n\n"
                        f"Document path: {file_path}\n\n"
                        "Document content (truncated if long):\n" + content[:4000]
                    )

                    completion = await llm_service.create_chat_completion(
                        messages=[{"role": "user", "content": prompt}],
                        model="gpt-4o-mini",
                        temperature=0.2,
                        stream=False,
                    )

                    if (
                        completion
                        and hasattr(completion, "choices")
                        and completion.choices
                    ):
                        output = completion.choices[0].message.content or ""
                        # Simple parsing: assume first paragraph summary, topics after 'Topics:' or comma list
                        lines = [l.strip() for l in output.split("\n") if l.strip()]
                        summary_text = None
                        topics_list: list[str] = []
                        if lines:
                            # First non-empty line(s) until a topics marker looks like summary
                            # Join first 1-3 lines as summary (bounded)
                            summary_text = " ".join(lines[:3])

                        # Find topics by scanning for commas or explicit marker
                        for line in lines:
                            lowered = line.lower()
                            if lowered.startswith("topics:"):
                                topic_str = line.split(":", 1)[1]
                                topics_list = [
                                    t.strip() for t in topic_str.split(",") if t.strip()
                                ]
                                break
                        if not topics_list:
                            # Fallback: last line as comma list if it has many commas
                            last = lines[-1] if lines else ""
                            if last.count(",") >= 2:
                                topics_list = [
                                    t.strip() for t in last.split(",") if t.strip()
                                ]

                        # Store back into metadata object
                        if summary_text:
                            metadata.summary = summary_text
                        if topics_list:
                            metadata.keywords = topics_list
                except Exception as e:
                    logger.warning(
                        f"LLM metadata enrichment failed for {file_path}: {e}"
                    )

            logger.info(f"Successfully extracted metadata for {file_path}")
            return metadata

        except Exception as e:
            logger.error(f"Failed to extract metadata from {file_path}: {e}")
            # Return basic metadata even if enhanced extraction fails
            return self._extract_basic_metadata(file_path)

    def _extract_basic_metadata(self, file_path: str) -> DocumentMetadata:
        """Extract basic file-level metadata."""
        import urllib.parse

        # Check if this is a URL (starts with http/https)
        parsed_url = urllib.parse.urlparse(file_path)
        if parsed_url.scheme in ("http", "https"):
            # Handle URL metadata
            return DocumentMetadata(
                file_name=parsed_url.path.split("/")[-1] or "index.html",
                file_path=file_path,  # Keep the full URL
                file_type=get_document_type_from_extension(file_path) or "html",
                file_size=0,  # URLs don't have file size
                file_extension=".html",  # Assume HTML for web content
                created_date=datetime.now(),  # Use current time for URLs
                modified_date=datetime.now(),
                accessed_date=datetime.now(),
                extraction_method="url_basic",
            )

        # Handle regular file paths
        path = Path(file_path)
        stat = path.stat()

        return DocumentMetadata(
            file_name=path.name,
            file_path=str(path.absolute()),
            file_type=get_document_type_from_extension(file_path),
            file_size=stat.st_size,
            file_extension=path.suffix.lower(),
            created_date=datetime.fromtimestamp(stat.st_ctime),
            modified_date=datetime.fromtimestamp(stat.st_mtime),
            accessed_date=datetime.fromtimestamp(stat.st_atime),
            extraction_method="basic",
        )

    async def _load_content(self, file_path: str) -> str:
        """Load document content."""
        try:
            with open(file_path, encoding="utf-8") as f:
                return f.read()
        except UnicodeDecodeError:
            # Try with different encoding
            with open(file_path, encoding="latin-1") as f:
                return f.read()

    def _extract_content_metadata(self, content: str) -> dict[str, Any]:
        """Extract content-based metadata."""
        return {
            "word_count": len(content.split()),
            "character_count": len(content),
            "paragraph_count": len([p for p in content.split("\n\n") if p.strip()]),
            "language": self._detect_language(content),
            "readability_score": self._calculate_readability(content),
        }

    def _extract_structural_metadata(
        self, content: str, file_ext: str
    ) -> dict[str, Any]:
        """Extract structural metadata based on document type."""
        if file_ext == ".md":
            return self._extract_markdown_structure(content)
        elif file_ext == ".html":
            return self._extract_html_structure(content)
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
                            "level": (
                                len(current_section.split("#")[1])
                                if "#" in current_section
                                else 1
                            ),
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

    def _extract_html_structure(self, content: str) -> dict[str, Any]:
        """Extract structure from HTML content."""
        try:
            import re

            # Extract title
            title_match = re.search(
                r"<title[^>]*>([^<]+)</title>", content, re.IGNORECASE
            )
            title = title_match.group(1).strip() if title_match else None

            # Extract headers (h1-h6)
            headers = []
            header_pattern = r"<h([1-6])[^>]*>([^<]+)</h[1-6]>"
            for match in re.finditer(header_pattern, content, re.IGNORECASE):
                level = int(match.group(1))
                text = match.group(2).strip()
                headers.append(f"{'#' * level} {text}")

            return {
                "title": title,
                "headers": headers,
                "sections": [],  # Could be enhanced with section extraction
            }
        except Exception as e:
            logger.warning(f"Failed to extract HTML structure: {e}")
            return {}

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

    def _detect_language(self, content: str) -> str:
        """Simple language detection (could be enhanced with external libraries)."""
        # Basic heuristic - could integrate with langdetect or similar
        if len(content) < 50:
            return "unknown"

        # Simple English detection
        english_indicators = [
            "the",
            "and",
            "is",
            "in",
            "to",
            "of",
            "a",
            "that",
            "it",
            "with",
        ]
        words = content.lower().split()
        english_count = sum(1 for word in words[:100] if word in english_indicators)

        if english_count > 10:
            return "en"
        return "unknown"

    def _calculate_readability(self, content: str) -> float:
        """Calculate basic readability score."""
        try:
            words = content.split()
            sentences = content.split(".")

            if len(sentences) == 0 or len(words) == 0:
                return 0.0

            avg_words_per_sentence = len(words) / len(sentences)
            avg_chars_per_word = sum(len(word) for word in words) / len(words)

            # Simple readability approximation
            score = (
                206.835
                - (1.015 * avg_words_per_sentence)
                - (84.6 * avg_chars_per_word / avg_words_per_sentence)
            )
            return max(0.0, min(100.0, score))
        except:
            return 0.0

    async def _extract_pdf_metadata(
        self, file_path: str, content: str
    ) -> dict[str, Any]:
        """Extract PDF-specific metadata."""
        try:
            import fitz  # PyMuPDF

            doc = fitz.open(file_path)
            metadata = doc.metadata

            enhanced = {
                "page_count": doc.page_count,
                "title": metadata.get("title"),
                "author": metadata.get("author"),
                "subject": metadata.get("subject"),
                "keywords": (
                    metadata.get("keywords", "").split(",")
                    if metadata.get("keywords")
                    else []
                ),
                "extraction_method": "pymupdf",
            }

            doc.close()
            return enhanced
        except Exception as e:
            logger.warning(f"Failed to extract PDF metadata: {e}")
            return {"extraction_method": "fallback"}

    async def _extract_docx_metadata(
        self, file_path: str, content: str
    ) -> dict[str, Any]:
        """Extract DOCX-specific metadata."""
        try:
            import docx

            doc = docx.Document(file_path)

            # Extract built-in properties
            props = doc.core_properties

            enhanced = {
                "title": props.title,
                "author": props.author,
                "subject": props.subject,
                "keywords": props.keywords.split(",") if props.keywords else [],
                "created_date": props.created,
                "modified_date": props.modified,
                "paragraph_count": len(doc.paragraphs),
                "extraction_method": "python-docx",
            }

            # Extract headers from styles
            headers = []
            for para in doc.paragraphs:
                if para.style.name.startswith("Heading"):
                    headers.append(para.text.strip())

            enhanced["headers"] = headers
            enhanced["title"] = enhanced["title"] or (headers[0] if headers else None)

            return enhanced
        except Exception as e:
            logger.warning(f"Failed to extract DOCX metadata: {e}")
            return {"extraction_method": "fallback"}

    async def _extract_markdown_metadata(
        self, file_path: str, content: str
    ) -> dict[str, Any]:
        """Extract Markdown-specific metadata."""
        # Extract YAML frontmatter if present
        frontmatter = {}
        if content.startswith("---"):
            try:
                import yaml

                parts = content.split("---", 2)
                if len(parts) >= 3:
                    frontmatter = yaml.safe_load(parts[1])
            except:
                pass

        # Extract structure
        structure = self._extract_markdown_structure(content)

        return {**frontmatter, **structure, "extraction_method": "markdown_parser"}

    async def _extract_html_metadata(
        self, file_path: str, content: str
    ) -> dict[str, Any]:
        """Extract HTML-specific metadata."""
        structure = self._extract_html_structure(content)

        # Extract meta tags
        meta_data = {}
        try:
            import re

            # Extract meta tags
            meta_pattern = (
                r'<meta[^>]+name=["\']([^"\']+)["\'][^>]+content=["\']([^"\']*)["\']'
            )
            for match in re.finditer(meta_pattern, content, re.IGNORECASE):
                name = match.group(1).lower()
                content_val = match.group(2)
                if name in ["description", "keywords", "author"]:
                    meta_data[name] = content_val
        except:
            pass

        return {**structure, **meta_data, "extraction_method": "html_parser"}

    async def _extract_text_metadata(
        self, file_path: str, content: str
    ) -> dict[str, Any]:
        """Extract plain text metadata."""
        return {
            **self._extract_generic_structure(content),
            "extraction_method": "text_parser",
        }

    async def _extract_json_metadata(
        self, file_path: str, content: str
    ) -> dict[str, Any]:
        """Extract JSON-specific metadata."""
        try:
            import json

            data = json.loads(content)

            # Extract structure info
            def count_structure(obj, depth=0):
                if isinstance(obj, dict):
                    return {
                        "type": "object",
                        "keys": list(obj.keys())[:10],  # Limit to first 10
                        "depth": depth,
                        "size": len(obj),
                    }
                elif isinstance(obj, list):
                    return {
                        "type": "array",
                        "length": len(obj),
                        "depth": depth,
                        "sample_types": list(
                            set(type(item).__name__ for item in obj[:5])
                        ),
                    }
                else:
                    return {"type": type(obj).__name__, "depth": depth}

            structure_info = count_structure(data)

            return {
                "json_structure": structure_info,
                "extraction_method": "json_parser",
            }
        except Exception as e:
            logger.warning(f"Failed to parse JSON metadata: {e}")
            return {"extraction_method": "fallback"}

    def _merge_metadata(
        self, base: DocumentMetadata, additional: dict[str, Any]
    ) -> DocumentMetadata:
        """Merge additional metadata into base metadata."""
        for key, value in additional.items():
            if hasattr(base, key) and value is not None:
                setattr(base, key, value)
        return base


# Global instance for easy access
metadata_extractor = MetadataExtractor()
