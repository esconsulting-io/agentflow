"""
Artifact parsers for converting XML content to structured data.

Uses generic XML-to-dict parsing for all artifact types.

``ARTIFACT_TYPES`` and ``STREAMING_ARTIFACT_TYPES`` are derived from the
``ARTIFACTS`` registry (populated by ``framework.artifacts.specs`` at import
time). Use the ``get_*`` helpers to access them lazily so import ordering
does not matter.
"""

import json
import re
from typing import Any

import xmltodict

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# ---------------------------------------------------------------------------
# Lazy-derived artifact type sets (populated from ARTIFACTS registry)
# ---------------------------------------------------------------------------

_artifact_types_cache: set[str] | None = None
_streaming_artifact_types_cache: set[str] | None = None


def get_artifact_types() -> set[str]:
    """All artifact type names, derived from the ARTIFACTS registry."""
    global _artifact_types_cache
    if _artifact_types_cache is None:
        from framework.artifacts.artifact import ARTIFACTS
        _artifact_types_cache = set(ARTIFACTS.keys())
    return _artifact_types_cache


def get_streaming_artifact_types() -> set[str]:
    """Artifact types that emit partial markers during streaming."""
    global _streaming_artifact_types_cache
    if _streaming_artifact_types_cache is None:
        from framework.artifacts.artifact import ARTIFACTS
        _streaming_artifact_types_cache = {k for k, v in ARTIFACTS.items() if v.supports_streaming}
    return _streaming_artifact_types_cache


def invalidate_artifact_type_caches() -> None:
    """Clear derived caches (call after dynamic registration or in tests)."""
    global _artifact_types_cache, _streaming_artifact_types_cache
    _artifact_types_cache = None
    _streaming_artifact_types_cache = None
    from framework.streaming import artifact_middleware
    artifact_middleware._buffered_tags_cache = None
    artifact_middleware._tag_open_pattern_cache = None


# Backward-compatible module-level names used by middleware and elsewhere.
# These are lazy properties — read via the functions above at runtime, but
# at import time we bind them to objects that support ``in`` / iteration.

class _LazySet:
    """Set-like wrapper that resolves from a callable on first access."""

    def __init__(self, resolver):
        self._resolver = resolver

    def __contains__(self, item):
        return item in self._resolver()

    def __iter__(self):
        return iter(self._resolver())

    def __len__(self):
        return len(self._resolver())

    def __or__(self, other):
        return self._resolver() | (other._resolver() if isinstance(other, _LazySet) else other)

    def __ror__(self, other):
        return (other._resolver() if isinstance(other, _LazySet) else other) | self._resolver()

    def __sub__(self, other):
        return self._resolver() - (other._resolver() if isinstance(other, _LazySet) else other)

    def __and__(self, other):
        return self._resolver() & (other._resolver() if isinstance(other, _LazySet) else other)

    def __rand__(self, other):
        return (other._resolver() if isinstance(other, _LazySet) else other) & self._resolver()

    def __eq__(self, other):
        resolved = self._resolver()
        return resolved == (other._resolver() if isinstance(other, _LazySet) else other)

    def __hash__(self):
        return hash(frozenset(self._resolver()))

    def __bool__(self):
        return bool(self._resolver())

    def __repr__(self):
        return repr(self._resolver())


ARTIFACT_TYPES: set[str] | _LazySet = _LazySet(get_artifact_types)
STREAMING_ARTIFACT_TYPES: set[str] | _LazySet = _LazySet(get_streaming_artifact_types)


# UI component tags that need buffering but NOT database storage
UI_COMPONENT_TAGS: set[str] = {
    "timeline",
    "kpi",
    "highlight",
    "code",
    "json",
    "quiz",
    "map",
    "badge",
    "task_list",
    "task",
    "cta",
    "word_cloud",
    "cite",
}

# UI component tags that should stream through raw text immediately.
UNBUFFERED_UI_COMPONENT_TAGS: set[str] = {
    "table",
    "line_chart",
    "bar_chart",
    "donut_chart",
    "sparkline",
    "calendar",
    "meetings",
}

SELF_CLOSING_TAGS: set[str] = {
    "badge",
    "cite",
}

ALL_BUFFERED_TAGS: set[str] | _LazySet = _LazySet(lambda: get_artifact_types() | UI_COMPONENT_TAGS)


def _extract_inner_content_from_artifact_xml(artifact_type: str, xml_content: str) -> str | None:
    """Extract inner content from <artifact_type ...>...</artifact_type>."""
    if not isinstance(xml_content, str) or not artifact_type:
        return None

    opening_tag_pattern = re.compile(
        rf"<{re.escape(artifact_type)}(?:\s+[^>]*)?>",
        re.IGNORECASE,
    )
    opening_tag_match = opening_tag_pattern.search(xml_content)
    if not opening_tag_match:
        return None

    closing_tag = f"</{artifact_type}>"
    closing_tag_index = xml_content.rfind(closing_tag)
    if closing_tag_index == -1 or closing_tag_index < opening_tag_match.end():
        return None

    return xml_content[opening_tag_match.end() : closing_tag_index]


def _parse_json_payload(raw_payload: str) -> dict[str, Any] | None:
    """
    Parse a JSON object/array payload from artifact inner text.

    Returns:
      - dict payloads as-is
      - list payloads wrapped as {"items": [...]}
      - scalar payloads wrapped as {"value": ...}
      - None when payload is not JSON-shaped or invalid JSON
    """
    if not isinstance(raw_payload, str):
        return None

    stripped_payload = raw_payload.strip()
    if not stripped_payload:
        return None

    if not (stripped_payload.startswith("{") or stripped_payload.startswith("[")):
        return None

    try:
        parsed_payload = json.loads(stripped_payload)
    except json.JSONDecodeError:
        return None

    if isinstance(parsed_payload, dict):
        return parsed_payload
    if isinstance(parsed_payload, list):
        return {"items": parsed_payload}
    return {"value": parsed_payload}


def parse_artifact_xml(artifact_type: str, xml_content: str) -> dict[str, Any]:
    """Parse artifact XML into structured dict using generic XML parsing.

    Args:
        artifact_type: The type of artifact (e.g., "draft_email")
        xml_content: The full XML content including tags

    Returns:
        Structured artifact content as a dict
    """
    try:
        # Fast path: many artifacts embed raw JSON inside the tag body.
        # Parsing that directly avoids XML parser failures when message text
        # contains angle brackets (e.g. Slack links like <https://...>).
        inner_content = _extract_inner_content_from_artifact_xml(
            artifact_type,
            xml_content,
        )
        if inner_content is not None:
            parsed_json_payload = _parse_json_payload(inner_content)
            if parsed_json_payload is not None:
                return parsed_json_payload

        # Parse XML to dict
        parsed = xmltodict.parse(xml_content)

        # Extract the artifact content (removes the outer tag)
        data = parsed.get(artifact_type, {})

        # Remove any XML attributes (prefixed with @)
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not k.startswith("@")}

        if isinstance(data, list):
            return {"items": data}

        if isinstance(data, str):
            stripped = data.strip()
            if not stripped:
                return {}

            try:
                parsed_json = json.loads(stripped)
            except json.JSONDecodeError:
                return {"value": stripped}

            if isinstance(parsed_json, dict):
                return parsed_json
            if isinstance(parsed_json, list):
                return {"items": parsed_json}
            return {"value": parsed_json}

        if data is None:
            return {}

        return {"value": data}

    except Exception as e:
        logger.error(f"Failed to parse {artifact_type} artifact: {e}")
        # Return raw content on parse error
        return {"raw_xml": xml_content, "parse_error": str(e)}


