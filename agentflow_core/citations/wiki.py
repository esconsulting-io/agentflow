"""Exact wiki read receipts; retained history remains subject to scope and retention.

A personal page's locator is ``wiki://<path>/<revision>/<digest>``; a team page's is ``wiki-team://`` with the same
parts, so a citation always resolves in the wiki it was read from.
"""

from datetime import datetime
import re
from urllib.parse import quote, unquote

from agentflow_core.database.base import WikiScope
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.wiki_paths import validate_wiki_page_path

_SCHEMES: dict[WikiScope, str] = {"personal": "wiki://", "team": "wiki-team://"}


def wiki_citation_locator(path: str, updated_at: datetime, digest: str, *, scope: WikiScope = "personal") -> str:
    """The persisted citation locator; the revision is the UTC wall clock without an offset (stable since v1)."""
    validate_wiki_page_path(path)
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("Invalid wiki revision identity")
    if scope not in _SCHEMES:
        raise ValueError("Invalid wiki scope")
    wall_clock = as_utc_aware(updated_at).replace(tzinfo=None)
    return f"{_SCHEMES[scope]}{quote(path, safe='')}/{wall_clock.isoformat(timespec='microseconds')}/{digest}"


def parse_wiki_citation_source(source: str) -> tuple[WikiScope, str, datetime, str]:
    """Return ``(scope, path, updated_at, digest)`` of an exact locator; anything else raises ``ValueError``."""
    if not isinstance(source, str):
        raise ValueError("Invalid wiki revision source")
    scope: WikiScope | None = None
    for name, scheme in _SCHEMES.items():
        if source.startswith(scheme):
            scope = name
    if scope is None:
        raise ValueError("Invalid wiki revision source")
    parts = source.removeprefix(_SCHEMES[scope]).split("/")
    if len(parts) != 3:
        raise ValueError("Invalid wiki revision source")
    path = unquote(parts[0], errors="strict")
    updated_at = datetime.fromisoformat(parts[1])
    if updated_at.tzinfo is not None or wiki_citation_locator(path, updated_at, parts[2], scope=scope) != source:
        raise ValueError("Invalid wiki revision source")
    return scope, path, as_utc_aware(updated_at), parts[2]


def parse_wiki_citation_locator(source: str) -> tuple[str, datetime, str]:
    """Return ``(path, updated_at, digest)`` of a personal or team locator."""
    _, path, updated_at, digest = parse_wiki_citation_source(source)
    return path, updated_at, digest
