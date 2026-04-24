"""Shared summarizer body for the three ``*_activity_timeline`` artifacts.

``account_activity_timeline``, ``contact_activity_timeline``, and
``opportunity_activity_timeline`` produce the same payload shape (interleaved
email + meeting items keyed by ``scope`` / ``scope_id``). Each artifact has its
own ``@artifact`` declaration + ``register_cached_tool`` binding, but the
summarizer body is identical. Import this helper from each sibling
``ARTIFACT.py`` so a future change to the preview shape is made once.

Underscore-prefixed filename is intentional — discovery only picks up
``ARTIFACT.py`` under ``artifacts/<type>/``, so this module is safely ignored
by the auto-import path and is only pulled in via explicit import.
"""

from __future__ import annotations

from typing import Any


def summarize_activity_timeline(result: dict[str, Any]) -> dict[str, Any]:
    """Compact preview of an activity-timeline tool result.

    Keeps the scope identifiers and type counts that the caller's context
    summary needs, plus the first three items so the agent can quote
    specifics without pulling the full cached payload back.

    Each caller artifact (account / contact / opportunity) sets its own
    ``title`` via a small wrapper so the inline card distinguishes them —
    the shared body supplies the subtitle + details payload.
    """
    items = result.get("items", [])
    total = result.get("total", len(items))
    return {
        "subtitle": f"{total} item{'s' if total != 1 else ''}",
        "scope": result.get("scope"),
        "scope_id": result.get("scope_id"),
        "total": total,
        "types": result.get("types", []),
        "preview": [
            {"type": it.get("type"), "title": it.get("title"), "timestamp": it.get("timestamp")}
            for it in items[:3]
            if isinstance(it, dict)
        ],
    }
