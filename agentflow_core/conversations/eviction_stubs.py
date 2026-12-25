"""Render and identify tool-result eviction notices in active conversation history."""

from collections.abc import Iterable, Mapping
import json
from typing import Any

from agentflow_core.context.message_roles import MessageRole, normalize_role

STUB_MARKER = "[Evicted "


def _build_stub(tool_name: str, call_id: str, *, artifact_ids: list[str] | None = None) -> str:
    artifact_hint = f" artifact_ids={json.dumps(artifact_ids, ensure_ascii=False)}." if artifact_ids is not None else ""
    return (
        f"{STUB_MARKER}{tool_name} result. "
        f"To re-fetch, call get_cached_result with cache_id='{call_id}'.{artifact_hint}]"
    )


def is_active_eviction_stub(history: Iterable[Mapping[str, Any]], cache_id: str) -> bool:
    """Return whether *cache_id* names an eviction stub in active history.

    This is deliberately request-scoped: the rebuilt durable history remains
    authoritative, while the current turn's in-memory stub is the only signal
    that a ``get_cached_result`` call was caused by hydration eviction.
    """
    if not cache_id:
        return False
    for message in history:
        if normalize_role(message.get("role")) != MessageRole.TOOL.value:
            continue
        tool_call_id = message.get("tool_call_id")
        if tool_call_id != cache_id and not cache_id.startswith("art_"):
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content.startswith(STUB_MARKER):
            continue
        if message.get("tool_call_id") == cache_id and f"cache_id='{cache_id}'" in content:
            return True
        if not cache_id.startswith("art_"):
            continue
        _, separator, encoded_ids = content.partition(" artifact_ids=")
        if not separator or not encoded_ids.endswith(".]"):
            continue
        try:
            artifact_ids = json.loads(encoded_ids[:-2])
        except json.JSONDecodeError:
            continue
        if isinstance(artifact_ids, list) and cache_id in artifact_ids:
            return True
    return False
