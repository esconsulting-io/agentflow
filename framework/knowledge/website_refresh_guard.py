"""Shared guard for website KBs that need a refresh before they can be searched.

Single source of truth so REST endpoints, the agent-scoped KB search, and the
agent runtime retrieval tool all reject stale website KBs identically. Pre-fix,
only ``app/endpoints/knowledge_bases/search.py`` enforced this; agents could
silently return stale results while the UI was telling the user to refresh.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

MAX_PROCESSING_ERROR_DETAIL_LENGTH = 240


def _format_processing_error(value: Any) -> str:
    """Keep user-facing crawl errors compact and single-line."""
    message = " ".join(str(value or "").split())
    if len(message) <= MAX_PROCESSING_ERROR_DETAIL_LENGTH:
        return message
    return f"{message[:MAX_PROCESSING_ERROR_DETAIL_LENGTH].rstrip()}..."


def website_requires_refresh(kb: Any) -> bool:
    """True if ``kb`` is a website KB that has been edited since its last crawl."""
    if getattr(kb, "source_type", None) != "website":
        return False
    website_config = (getattr(kb, "source_config", None) or {}).get("website") or {}
    return bool(website_config.get("needs_refresh"))


def _website_search_block(kb: Any) -> tuple[str, str] | None:
    """Return the block kind and user-facing reason for a website KB."""
    if getattr(kb, "source_type", None) != "website":
        return None

    website_config = (getattr(kb, "source_config", None) or {}).get("website") or {}
    processing_status = str(website_config.get("processing_status") or "").lower()
    kb_name = getattr(kb, "name", "Website KB")

    if processing_status in {"queued", "processing"}:
        return ("processing", f"Website knowledge base '{kb_name}' is still processing and cannot be searched yet")

    if processing_status == "failed":
        error = _format_processing_error(website_config.get("processing_error"))
        suffix = f": {error}" if error else ""
        return ("failed", f"Website knowledge base '{kb_name}' failed to process{suffix}")

    if website_config.get("needs_refresh"):
        return ("refresh", f"Website knowledge base '{kb_name}' must be refreshed before search")

    return None


def website_search_block_reason(kb: Any) -> str | None:
    """Return the user-facing reason a website KB cannot be searched yet."""
    block = _website_search_block(kb)
    return block[1] if block else None


def raise_if_website_requires_refresh(kb: Any) -> None:
    """Raise HTTP 409 if ``kb`` is a website KB that search cannot safely query."""
    reason = website_search_block_reason(kb)
    if reason:
        raise HTTPException(status_code=409, detail=reason)


def raise_if_any_website_requires_refresh(knowledge_bases: list[Any]) -> None:
    """Raise HTTP 409 listing every website KB that search cannot safely query.

    Collecting all blocked KBs (instead of raising on the first) lets the UI
    surface every KB that needs action in one round-trip.
    """
    blocked: list[tuple[Any, str, str]] = []
    for kb in knowledge_bases:
        block = _website_search_block(kb)
        if block:
            kind, reason = block
            blocked.append((kb, kind, reason))

    if not blocked:
        return
    if all(kind == "refresh" for _kb, kind, _reason in blocked):
        names = ", ".join(f"'{kb.name}'" for kb, _kind, _reason in blocked)
        raise HTTPException(
            status_code=409,
            detail=f"Website knowledge base(s) must be refreshed before search: {names}",
        )
    raise HTTPException(
        status_code=409,
        detail="; ".join(reason for _kb, _kind, reason in blocked),
    )
