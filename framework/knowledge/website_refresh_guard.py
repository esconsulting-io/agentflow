"""Shared guard for website KBs that need a refresh before they can be searched.

Single source of truth so REST endpoints, the agent-scoped KB search, and the
agent runtime retrieval tool all reject stale website KBs identically. Pre-fix,
only ``app/endpoints/knowledge_bases/search.py`` enforced this; agents could
silently return stale results while the UI was telling the user to refresh.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException


def website_requires_refresh(kb: Any) -> bool:
    """True if ``kb`` is a website KB that has been edited since its last crawl."""
    if getattr(kb, "source_type", None) != "website":
        return False
    website_config = (getattr(kb, "source_config", None) or {}).get("website") or {}
    return bool(website_config.get("needs_refresh"))


def raise_if_website_requires_refresh(kb: Any) -> None:
    """Raise HTTP 409 if ``kb`` is a stale website KB. Single-KB guard."""
    if website_requires_refresh(kb):
        raise HTTPException(
            status_code=409,
            detail=f"Website knowledge base '{kb.name}' must be refreshed before search",
        )


def raise_if_any_website_requires_refresh(knowledge_bases: list[Any]) -> None:
    """Raise HTTP 409 listing every stale website KB in ``knowledge_bases``.

    Collecting all stale KBs (instead of raising on the first) lets the UI
    surface every KB the user needs to refresh in one round-trip.
    """
    stale = [kb for kb in knowledge_bases if website_requires_refresh(kb)]
    if not stale:
        return
    names = ", ".join(f"'{kb.name}'" for kb in stale)
    raise HTTPException(
        status_code=409,
        detail=f"Website knowledge base(s) must be refreshed before search: {names}",
    )
