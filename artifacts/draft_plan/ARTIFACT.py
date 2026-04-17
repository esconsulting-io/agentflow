"""Artifact registration for ``draft_plan``."""

from __future__ import annotations

from typing import Any

from framework.artifacts import artifact


@artifact(
    type="draft_plan",
    label="Plan",
    icon="checklist",
    streaming_status="Planning",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    steps = content.get("steps", [])
    return {
        "title": content.get("title") or content.get("original_query", "?"),
        "step_count": len(steps),
        "step_names": [s.get("content", "?") for s in steps if isinstance(s, dict)][:5],
    }
