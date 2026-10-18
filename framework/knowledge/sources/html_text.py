"""Shared HTML extraction for web pages and uploaded documents."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
import re

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString

from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()

_CONTENT_ROOT_SELECTORS = (
    "main",
    "article",
    '[role="main"]',
    ".content",
    ".main-content",
    ".post-content",
    ".entry-content",
    "#content",
    "#main",
)
_REMOVED_TAGS = ("script", "style", "nav", "footer", "header", "aside", "noscript", "template", "svg")
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCK_TAGS = _HEADINGS | frozenset({"p", "li", "dt", "dd", "pre", "table", "ul", "ol"})
_WHITESPACE_RE = re.compile(r"\s+")
_DUPLICATE_RATIO_WARNING_THRESHOLD = 0.25
_DUPLICATE_RATIO_MIN_CANDIDATES = 10


@dataclass(frozen=True)
class HtmlTextExtraction:
    """Extracted page text and parser-quality measurements."""

    text: str
    blocks: tuple[str, ...]
    candidate_block_count: int
    duplicate_block_count: int
    duplicate_block_ratio: float


def _normalize_for_comparison(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _inline_text(tag: Tag) -> str:
    """Return a block's own text without nested list/table blocks.

    List and definition-list items commonly wrap their copy in ``<p>`` (or
    another inline container).  Those paragraphs are part of the item and
    must be retained; nested list/table blocks are handled separately by the
    structural walkers below.
    """
    parts: list[str] = []
    for child in tag.children:
        if isinstance(child, NavigableString):
            parts.append(str(child))
        elif isinstance(child, Tag):
            if child.name.lower() in {"ul", "ol", "table", "li", "dt", "dd"}:
                continue
            parts.append(child.get_text(" ", strip=True))
    return _normalize_for_comparison(" ".join(parts))


def _table_rows(table: Tag) -> Iterator[str]:
    caption = table.find("caption", recursive=False)
    if caption is not None:
        yield _normalize_for_comparison(caption.get_text(" ", strip=True))
    for row in table.find_all("tr"):
        cells = row.find_all(("th", "td"), recursive=False)
        values = [_normalize_for_comparison(cell.get_text(" ", strip=True)) for cell in cells]
        if any(values):
            yield " | ".join(values)


def _walk_list(list_tag: Tag) -> Iterator[str]:
    ordered = list_tag.name.lower() == "ol"
    items = list_tag.find_all("li", recursive=False)
    for index, item in enumerate(items, start=1):
        text = _inline_text(item)
        if text:
            prefix = f"{index}. " if ordered else "- "
            yield prefix + text
        for nested in item.find_all(("ul", "ol"), recursive=False):
            yield from _walk_list(nested)


def _emit_block(tag: Tag) -> Iterator[str]:
    name = tag.name.lower()
    if name in _HEADINGS:
        text = _inline_text(tag)
        if text:
            yield f"{'#' * int(name[1:])} {text}"
        return

    if name in {"p", "dt", "dd", "li"}:
        text = _inline_text(tag)
        if text:
            yield f"- {text}" if name == "li" else text
        if name == "li":
            for nested in tag.find_all(("ul", "ol"), recursive=False):
                yield from _walk_list(nested)
        return

    if name == "pre":
        text = tag.get_text("", strip=False).replace("\r\n", "\n").replace("\r", "\n").strip()
        if text:
            yield text
        return

    if name == "table":
        yield from _table_rows(tag)
        return

    if name in {"ul", "ol"}:
        yield from _walk_list(tag)


def _walk_container(container: Tag | BeautifulSoup) -> Iterator[str]:
    direct_text: list[str] = []

    def flush_direct_text() -> Iterator[str]:
        if direct_text:
            text = _normalize_for_comparison(" ".join(direct_text))
            direct_text.clear()
            if text:
                yield text

    for child in container.children:
        if isinstance(child, NavigableString):
            direct_text.append(str(child))
            continue
        if not isinstance(child, Tag):
            continue

        name = child.name.lower()
        if name in _BLOCK_TAGS:
            yield from flush_direct_text()
            yield from _emit_block(child)
            continue

        # Inline descendants belong to the surrounding block. Containers with
        # semantic descendants are traversed without emitting their aggregate
        # descendant text, which prevents parent/child duplication.
        if child.find(_BLOCK_TAGS):
            yield from flush_direct_text()
            yield from _walk_container(child)
        else:
            direct_text.append(child.get_text(" ", strip=True))

    yield from flush_direct_text()


def extract_html_text(soup: BeautifulSoup, *, full_document: bool = False) -> HtmlTextExtraction:
    """Extract disjoint, whitespace-preserving semantic blocks from HTML."""
    title_tag = soup.find("title")
    title = title_tag.get_text(" ", strip=True) if isinstance(title_tag, Tag) else ""

    removed_tags = ("script", "style", "nav", "noscript", "template") if full_document else _REMOVED_TAGS
    for element in soup(removed_tags):
        element.decompose()

    root: Tag | BeautifulSoup = soup.body or soup
    if full_document:
        for image in soup.find_all("img"):
            alt = image.get("alt")
            image.replace_with(alt if isinstance(alt, str) else "")
    else:
        for selector in _CONTENT_ROOT_SELECTORS:
            selected = soup.select_one(selector)
            if selected is not None:
                root = selected
                break

    candidates: list[str] = []
    if title:
        candidates.append(f"# {title}")
    candidates.extend(block for block in _walk_container(root) if block)

    seen: set[str] = set()
    blocks: list[str] = []
    for block in candidates:
        comparison_key = _normalize_for_comparison(block)
        if not comparison_key or (not full_document and comparison_key in seen):
            continue
        seen.add(comparison_key)
        blocks.append(block)

    duplicate_count = len(candidates) - len(blocks)
    candidate_count = len(candidates)
    duplicate_ratio = duplicate_count / candidate_count if candidate_count else 0.0
    if candidate_count >= _DUPLICATE_RATIO_MIN_CANDIDATES and duplicate_ratio >= _DUPLICATE_RATIO_WARNING_THRESHOLD:
        logger.warning(
            "HTML extraction produced an unusually high duplicate-block ratio",
            extra={
                "candidate_block_count": candidate_count,
                "duplicate_block_count": duplicate_count,
                "duplicate_block_ratio": duplicate_ratio,
            },
        )

    return HtmlTextExtraction(
        text="\n\n".join(blocks),
        blocks=tuple(blocks),
        candidate_block_count=candidate_count,
        duplicate_block_count=duplicate_count,
        duplicate_block_ratio=duplicate_ratio,
    )


async def read_html(file_path: str) -> tuple[str, dict]:
    """Read every document section while excluding executable and navigation markup."""

    def read_sync():
        soup = BeautifulSoup(Path(file_path).read_text(encoding="utf-8"), "html.parser")
        extraction = extract_html_text(soup, full_document=True)
        return extraction.text, {
            "html_extraction": {
                "candidate_block_count": extraction.candidate_block_count,
                "duplicate_block_count": extraction.duplicate_block_count,
                "duplicate_block_ratio": extraction.duplicate_block_ratio,
            }
        }

    return await run_with_timeout(read_sync, timeout_type="general", wrap_errors=False)
