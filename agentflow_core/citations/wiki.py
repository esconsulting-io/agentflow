"""Exact wiki read receipts; retained history remains subject to personal scope and retention."""

from datetime import datetime
import re
from urllib.parse import quote, unquote

from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.wiki_paths import validate_wiki_page_path


def wiki_citation_locator(path: str, updated_at: datetime, digest: str) -> str:
    """The persisted citation locator; the revision is the UTC wall clock without an offset (stable since v1)."""
    validate_wiki_page_path(path)
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("Invalid wiki revision identity")
    wall_clock = as_utc_aware(updated_at).replace(tzinfo=None)
    return f"wiki://{quote(path, safe='')}/{wall_clock.isoformat(timespec='microseconds')}/{digest}"


def parse_wiki_citation_locator(source: str) -> tuple[str, datetime, str]:
    if not isinstance(source, str) or not source.startswith("wiki://"):
        raise ValueError("Invalid wiki revision source")
    parts = source.removeprefix("wiki://").split("/")
    if len(parts) != 3:
        raise ValueError("Invalid wiki revision source")
    path = unquote(parts[0], errors="strict")
    updated_at = datetime.fromisoformat(parts[1])
    if updated_at.tzinfo is not None or wiki_citation_locator(path, updated_at, parts[2]) != source:
        raise ValueError("Invalid wiki revision source")
    return path, as_utc_aware(updated_at), parts[2]
