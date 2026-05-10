"""
Utilities for progressive draft_plan payload extraction.

The middleware uses this module to persist stable, monotonic partial plan content
while a <draft_plan> artifact is still streaming.
"""

from __future__ import annotations

import re
from typing import Any

_TAG_FLAGS = re.IGNORECASE | re.DOTALL


def _collapse_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _strip_xml_tags(value: str) -> str:
    return _collapse_whitespace(re.sub(r"<[^>]+>", " ", value))


def _extract_closed_tag(xml_fragment: str, tag_name: str) -> str:
    match = re.search(rf"<{tag_name}>(.*?)</{tag_name}>", xml_fragment, _TAG_FLAGS)
    if not match:
        return ""
    return _strip_xml_tags(match.group(1))


def _normalize_step_status(value: str) -> str:
    normalized = value.strip().lower()
    if normalized in {"completed", "complete"}:
        return "completed"
    if normalized in {"in_progress", "executing"}:
        return "in_progress"
    return "pending"


def _parse_step_order(raw_order: str, default_order: int) -> int:
    if not raw_order:
        return default_order
    try:
        return int(raw_order.strip())
    except (ValueError, TypeError):
        return default_order


def _extract_closed_steps(xml_fragment: str) -> list[dict[str, Any]]:
    step_matches = re.finditer(r"<step(?:\s+[^>]*)?>(.*?)</step>", xml_fragment, _TAG_FLAGS)
    steps: list[dict[str, Any]] = []

    for index, step_match in enumerate(step_matches, start=1):
        step_xml = step_match.group(1)
        content = _extract_closed_tag(step_xml, "content")
        if not content:
            content = _strip_xml_tags(step_xml)
        if not content:
            continue

        step_id = _extract_closed_tag(step_xml, "id") or f"step_{index}"
        status = _normalize_step_status(_extract_closed_tag(step_xml, "status"))
        order = _parse_step_order(_extract_closed_tag(step_xml, "order"), len(steps))

        steps.append(
            {
                "id": step_id,
                "content": content,
                "status": status,
                "order": order,
            }
        )

    return steps


def parse_partial_draft_plan_xml(xml_fragment: str) -> dict[str, Any]:
    """
    Extract stable partial content from a potentially incomplete <draft_plan> payload.

    Canonical contract:
      {
        "title"?: str,
        "summary"?: str,
        "goal"?: str,
        "steps"?: [{"id","content","status","order"}]
      }

    This only captures closed inner tags, so each update is monotonic.
    """
    if not isinstance(xml_fragment, str) or "<draft_plan" not in xml_fragment.lower():
        return {}

    content: dict[str, Any] = {}

    title = _extract_closed_tag(xml_fragment, "title")
    summary = _extract_closed_tag(xml_fragment, "summary")
    goal = _extract_closed_tag(xml_fragment, "goal")
    steps = _extract_closed_steps(xml_fragment)

    if title:
        content["title"] = title
    if summary:
        content["summary"] = summary
    if goal:
        content["goal"] = goal
    if steps:
        content["steps"] = steps

    return content


def compute_plan_render_meta(content: dict[str, Any] | None) -> tuple[bool, int]:
    """
    Return (has_renderable_payload, renderable_unit_count) for draft_plan artifact content.

    The unit count drives the streaming dedup gate in ArtifactMiddleware so a
    monotonic count gives a stable backstop against backwards regressions.
    """
    if not isinstance(content, dict):
        return (False, 0)

    steps = content.get("steps")
    step_count = len(steps) if isinstance(steps, list) else 0
    has_header = any(
        isinstance(content.get(key), str) and content.get(key, "").strip() for key in ("title", "summary", "goal")
    )

    unit_count = step_count + (1 if has_header else 0)
    return (unit_count > 0, unit_count)
