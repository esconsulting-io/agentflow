"""Exact wiki read receipts; retained history remains subject to personal scope and retention."""

from datetime import datetime
import re
from urllib.parse import quote, unquote

from framework.wiki.wiki_service import validate_wiki_page_path


def wiki_citation_locator(path: str, updated_at: datetime, digest: str) -> str:
    validate_wiki_page_path(path)
    if updated_at.tzinfo is not None or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("Invalid wiki revision identity")
    return f"wiki://{quote(path, safe='')}/{updated_at.isoformat(timespec='microseconds')}/{digest}"


def parse_wiki_citation_locator(source: str) -> tuple[str, datetime, str]:
    if not isinstance(source, str) or not source.startswith("wiki://"):
        raise ValueError("Invalid wiki revision source")
    parts = source.removeprefix("wiki://").split("/")
    if len(parts) != 3:
        raise ValueError("Invalid wiki revision source")
    path = unquote(parts[0], errors="strict")
    updated_at = datetime.fromisoformat(parts[1])
    if wiki_citation_locator(path, updated_at, parts[2]) != source:
        raise ValueError("Invalid wiki revision source")
    return path, updated_at, parts[2]
