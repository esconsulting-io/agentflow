"""Shared search-availability rules for website knowledge bases."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

MAX_PROCESSING_ERROR_DETAIL_LENGTH = 240


def website_requires_refresh(kb: Any) -> bool:
    """True if ``kb`` is a website KB that has been edited since its last crawl."""
    if getattr(kb, "source_type", None) != "website":
        return False
    website_config = (getattr(kb, "source_config", None) or {}).get("website") or {}
    return bool(website_config.get("needs_refresh"))


def _website_search_block(kb: Any) -> str | None:
    """Return the user-facing reason a website KB has no searchable published index."""
    if getattr(kb, "source_type", None) != "website":
        return None

    website_config = (getattr(kb, "source_config", None) or {}).get("website") or {}
    processing_status = str(website_config.get("processing_status") or "").lower()
    kb_name = getattr(kb, "name", "Website KB")

    if processing_status in {"queued", "processing"}:
        return f"Website knowledge base '{kb_name}' is still processing and cannot be searched yet"

    if processing_status == "failed":
        # Keep user-facing crawl errors compact and single-line.
        error = " ".join(str(website_config.get("processing_error") or "").split())
        if len(error) > MAX_PROCESSING_ERROR_DETAIL_LENGTH:
            error = f"{error[:MAX_PROCESSING_ERROR_DETAIL_LENGTH].rstrip()}..."
        suffix = f": {error}" if error else ""
        return f"Website knowledge base '{kb_name}' failed to process{suffix}"

    return None


def website_search_block_reason(kb: Any) -> str | None:
    """Return the user-facing reason a website KB cannot be searched yet."""
    return _website_search_block(kb)


def raise_if_website_search_blocked(kb: Any) -> None:
    """Raise HTTP 409 if ``kb`` has no searchable published website index."""
    reason = website_search_block_reason(kb)
    if reason:
        raise HTTPException(status_code=409, detail=reason)


def raise_if_any_website_search_blocked(knowledge_bases: list[Any]) -> None:
    """Raise HTTP 409 listing every website KB without a searchable index.

    Collecting all blocked KBs (instead of raising on the first) lets the UI
    surface every KB that needs action in one round-trip.
    """
    blocked = [reason for kb in knowledge_bases if (reason := _website_search_block(kb))]

    if not blocked:
        return
    raise HTTPException(
        status_code=409,
        detail="; ".join(blocked),
    )


def partition_searchable_knowledge_bases(
    knowledge_bases: list[Any],
) -> tuple[list[Any], list[dict[str, str]]]:
    """Partition KBs without I/O so one blocked website cannot poison a broad search.

    ``needs_refresh`` deliberately does not block: until an explicit refresh is
    requested, search continues against the last published index. Processing
    and failed website KBs are omitted with structured errors because they do
    not have a known searchable publication.
    """
    searchable: list[Any] = []
    errors: list[dict[str, str]] = []
    for kb in knowledge_bases:
        reason = website_search_block_reason(kb)
        if reason is None:
            searchable.append(kb)
            continue
        errors.append(
            {
                "kb_id": str(kb.id),
                "kb_name": str(kb.name),
                "error": "WebsiteSearchBlocked",
                "message": reason,
            }
        )
    return searchable, errors
