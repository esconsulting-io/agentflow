"""Context-usage snapshots for Agent Lab diagnostics.

The public assistant metadata surface gets only the compact summary returned by
``public_context_usage_from_metrics``. Raw item text stays in the private detail
payload and is exposed only through the debug-gated Agent Lab candidate endpoint.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import re
from typing import Any

from framework.llm import usage_helpers
from framework.llm.model_registry import get_model_context_window
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data, is_sensitive_key, redact_text

logger = get_logger()

# Marks a call whose turn opted into debug capture (``debug=true`` -> ``persist_trace_phases``). It gates the private
# context-usage detail read for non-Agent-Lab conversations and is surfaced as assistant metadata.
DEBUG_CAPTURE_METRIC_KEY = "debug_capture"
CONTEXT_USAGE_SUMMARY_METRIC_KEY = "primary_context_usage_summary"
CONTEXT_USAGE_DETAIL_METRIC_KEY = "primary_context_usage_detail"
CONTEXT_USAGE_PRIVACY_SCAN_VERSION = 1
_CONTEXT_PRIVACY_SCAN_MAX_DEPTH = 64
_CONTEXT_PRIVACY_SCAN_MAX_NODES = 10_000
PRIVATE_CONTEXT_USAGE_METRIC_KEYS = frozenset({CONTEXT_USAGE_DETAIL_METRIC_KEY})

_CATEGORY_DEFS: tuple[tuple[str, str], ...] = (
    ("instructions", "System instructions"),
    ("prompt_blocks", "Prompt blocks"),
    ("session_context", "Session context"),
    ("request_context", "Request context"),
    ("turn_context", "Turn context"),
    ("system_reminders", "System reminders"),
    ("system_events", "System events"),
    ("knowledge_files", "Knowledge & files"),
    ("tools", "Tools"),
    ("conversation", "Conversation"),
)
_CATEGORY_LABELS: dict[str, str] = dict(_CATEGORY_DEFS)
_CATEGORY_ORDER = [category_id for category_id, _label in _CATEGORY_DEFS]

_PROMPT_BLOCK_RE = re.compile(
    r"<(?P<tag>[A-Za-z_][A-Za-z0-9_.-]*)(?:\s[^>]*)?>(?P<body>.*?)</(?P=tag)>",
    re.DOTALL,
)

_KNOWLEDGE_TAGS = {
    "retrieved_knowledge",
    "attached_document",
    "resolved_mention",
    "archival_memory",
    "conversation_recall",
    "conversation_memory",
    "user_profile_memory",
}
_SURFACE_CLASSIFICATIONS: dict[str, tuple[str, str]] = {
    "request_context": ("request_context", "runtime_context"),
    "turn_context": ("turn_context", "runtime_context"),
    "system_context": ("turn_context", "runtime_context"),
    "system_reminders": ("system_reminders", "runtime_reminder"),
    "system_events": ("system_events", "system_event"),
}
_SESSION_CONTEXT_TAGS = {"current_user"}
_SYSTEM_INSTRUCTION_TAGS = {"response_preferences"}
_PUBLIC_CATEGORY_KEYS = frozenset({"id", "label", "tokens", "item_count"})


def attach_context_usage_snapshot(context: Any, snapshot: dict[str, Any]) -> None:
    """Attach a prebuilt context-usage snapshot to execution metrics."""
    context.add_custom_metric(CONTEXT_USAGE_SUMMARY_METRIC_KEY, snapshot["summary"])
    context.add_custom_metric(CONTEXT_USAGE_DETAIL_METRIC_KEY, snapshot["detail"])


def build_context_usage_snapshot(
    *,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    model: str,
) -> dict[str, Any]:
    """Build per-category usage from the exact outbound request payload."""
    builder = _ContextUsageBuilder(model=model)
    for index, message in enumerate(messages):
        builder.add_message(message, index=index)
    for index, tool_def in enumerate(tools or []):
        builder.add_tool(tool_def, index=index)

    categories = [category for category in builder.categories() if category["tokens"] > 0 or category["items"]]
    context_window_tokens = _model_context_window(model)
    summary = {
        "version": 1,
        "context_window_tokens": context_window_tokens,
        "detail_available": True,
        "categories": [
            {
                "id": category["id"],
                "label": category["label"],
                "tokens": category["tokens"],
                "item_count": len(category["items"]),
            }
            for category in categories
        ],
    }
    detail = {
        "version": 1,
        "model": model,
        "generated_at": datetime.now(UTC).isoformat(),
        "context_window_tokens": context_window_tokens,
        "categories": categories,
    }
    return {"summary": summary, "detail": detail}


def public_context_usage_from_metrics(metrics: dict[str, Any]) -> dict[str, Any] | None:
    """Return the safe public context usage shape from execution custom metrics."""
    raw_summary = metrics.get(CONTEXT_USAGE_SUMMARY_METRIC_KEY)
    if not isinstance(raw_summary, dict):
        return None
    if raw_summary.get("version") != 1:
        return None
    categories = _public_categories(raw_summary.get("categories"))
    if categories is None or not categories:
        return None

    input_tokens = _context_usage_input_tokens(metrics)
    if input_tokens is None:
        return None
    categories = _reconcile_public_categories(categories, input_tokens)
    context_window = _context_usage_window_tokens(metrics, raw_summary)
    usage_ratio = (
        float(input_tokens) / float(context_window) if context_window is not None and context_window > 0 else None
    )

    result: dict[str, Any] = {
        "version": 1,
        "categories": categories,
        "detail_available": raw_summary.get("detail_available") is True,
        "input_tokens": input_tokens,
    }
    if context_window is not None and context_window > 0:
        result["context_window_tokens"] = context_window
    if usage_ratio is not None:
        result["usage_ratio"] = usage_ratio

    return result


def context_usage_detail_from_metrics(metrics: dict[str, Any]) -> dict[str, Any] | None:
    """Return the private raw detail payload when present and well-shaped."""
    detail = metrics.get(CONTEXT_USAGE_DETAIL_METRIC_KEY)
    if not isinstance(detail, dict):
        return None
    if detail.get("version") != 1:
        return None
    raw_categories = detail.get("categories")
    if not isinstance(raw_categories, list):
        return None
    categories: list[dict[str, Any]] = []
    seen_category_ids: set[str] = set()
    for category in raw_categories:
        if not isinstance(category, dict):
            return None
        category_id = category.get("id")
        tokens = _metric_token_count(category.get("tokens"))
        if not isinstance(category_id, str) or category_id not in _CATEGORY_LABELS:
            return None
        if tokens is None:
            return None
        if category_id in seen_category_ids:
            return None
        seen_category_ids.add(category_id)
        raw_items = category.get("items")
        if not isinstance(raw_items, list):
            return None
        items: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                return None
            item_id = item.get("id")
            item_tokens = _metric_token_count(item.get("tokens"))
            item_label = item.get("label")
            source_type = item.get("source_type")
            if not isinstance(item_id, str) or not item_id or item_id != item_id.strip():
                return None
            if (
                not isinstance(item_label, str)
                or not item_label
                or item_label != item_label.strip()
                or item_tokens is None
            ):
                return None
            if not isinstance(source_type, str) or not source_type or source_type != source_type.strip():
                return None
            content = item.get("content")
            metadata = item.get("metadata")
            render_order = _metric_token_count(item.get("render_order"))
            if render_order is None or not isinstance(content, str) or not isinstance(metadata, dict):
                return None
            clean_item = {
                "id": item_id,
                "label": item_label,
                "source_type": source_type,
                "tokens": item_tokens,
                "content": content,
                "metadata": metadata,
                "render_order": render_order,
            }
            items.append(clean_item)
        if tokens > 0 or items:
            categories.append(
                {"id": category_id, "label": _CATEGORY_LABELS[category_id], "tokens": tokens, "items": items}
            )
    if not categories:
        return None
    input_tokens = _context_usage_input_tokens(metrics)
    if input_tokens is None:
        return None
    categories = _reconcile_detail_categories(categories, input_tokens)
    ordered_items = _ordered_context_items(categories)
    return {
        "version": 1,
        "model": detail.get("model") if isinstance(detail.get("model"), str) else None,
        "generated_at": detail.get("generated_at") if isinstance(detail.get("generated_at"), str) else None,
        "context_window_tokens": _context_usage_window_tokens(metrics, detail),
        "categories": categories,
        "ordered_items": ordered_items,
    }


class _ContextUsageBuilder:
    def __init__(self, *, model: str) -> None:
        self._model = model
        self._items: dict[str, list[dict[str, Any]]] = {category_id: [] for category_id in _CATEGORY_ORDER}
        self._render_order = 0

    def categories(self) -> list[dict[str, Any]]:
        return [
            {
                "id": category_id,
                "label": _CATEGORY_LABELS[category_id],
                "tokens": sum(item["tokens"] for item in self._items[category_id]),
                "items": self._items[category_id],
            }
            for category_id in _CATEGORY_ORDER
        ]

    def add_message(self, message: dict[str, Any], *, index: int) -> None:
        role = _message_role(message)
        text = _message_text(message)
        if not text.strip():
            return
        category_counts = {category_id: len(items) for category_id, items in self._items.items()}
        if role == "system":
            self._add_system_message(text, index=index)
        elif role == "user":
            self._add_user_message(text, index=index)
        else:
            self._add_item(
                "conversation",
                f"{role.title() if role else 'Conversation'} message {index + 1}",
                role,
                text,
                _message_identity_metadata(message, index=index),
            )
        contains_sensitive_data = _message_contains_sensitive_data(message)
        for category_id, items in self._items.items():
            for item in items[category_counts[category_id] :]:
                item["metadata"]["_privacy_scan_version"] = CONTEXT_USAGE_PRIVACY_SCAN_VERSION
                item["metadata"]["_contains_sensitive_data"] = contains_sensitive_data

    def add_tool(self, tool_def: dict[str, Any], *, index: int) -> None:
        label = _tool_label(tool_def) or f"Tool schema {index + 1}"
        content = _json_text(tool_def)
        self._add_item("tools", label, "tool_schema", content)

    def _add_system_message(self, text: str, *, index: int) -> None:
        sections = _xml_sections(text)
        if not sections:
            self._add_item("instructions", f"System instructions {index + 1}", "system_message", text)
            return
        cursor = 0
        for section in sections:
            start, end = section["span"]
            if start > cursor:
                self._add_system_instruction_chunk(text[cursor:start], index=index, start=cursor, end=start)
            category_id, source_type = _system_section_classification(section["tag"])
            self._add_item(
                category_id,
                _humanize_label(section["tag"]),
                source_type,
                section["text"],
                {"tag": section["tag"], "message_index": index, "start_offset": start, "end_offset": end},
            )
            cursor = end
        if cursor < len(text):
            self._add_system_instruction_chunk(text[cursor:], index=index, start=cursor, end=len(text))

    def _add_system_instruction_chunk(self, text: str, *, index: int, start: int, end: int) -> None:
        if text.strip():
            self._add_item(
                "instructions",
                f"System instructions {len(self._items['instructions']) + 1}",
                "system_message",
                text,
                {"message_index": index, "start_offset": start, "end_offset": end},
            )

    def _add_user_message(self, text: str, *, index: int) -> None:
        sections = _xml_sections(text)
        if not sections:
            self._add_user_message_chunk(text, index=index, start=0, end=len(text))
            return

        cursor = 0
        for section in sections:
            tag = section["tag"]
            start, end = section["span"]
            metadata = {"tag": tag, "message_index": index, "start_offset": start, "end_offset": end}
            classification = _SURFACE_CLASSIFICATIONS.get(tag)
            if classification is not None:
                category_id, source_type = classification
            elif tag in _KNOWLEDGE_TAGS or any(f"<{marker}" in section["text"] for marker in _KNOWLEDGE_TAGS):
                category_id, source_type = "knowledge_files", "retrieved_context"
            else:
                category_id, source_type = "prompt_blocks", "prompt_block"

            if start > cursor:
                self._add_user_message_chunk(text[cursor:start], index=index, start=cursor, end=start)
            self._add_item(
                category_id,
                _humanize_label(tag),
                source_type,
                section["text"],
                metadata,
            )
            cursor = end

        if cursor < len(text):
            self._add_user_message_chunk(text[cursor:], index=index, start=cursor, end=len(text))

    def _add_user_message_chunk(self, text: str, *, index: int, start: int, end: int) -> None:
        if text.strip():
            self._add_item(
                "conversation",
                f"User message {index + 1}",
                "user_message",
                text,
                {"message_index": index, "start_offset": start, "end_offset": end},
            )

    def _add_item(
        self,
        category_id: str,
        label: str,
        source_type: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        text = content.strip()
        if not text:
            return
        tokens = _count_tokens(self._model, text)
        item_id = f"{category_id}-{len(self._items[category_id]) + 1}"
        render_order = self._render_order
        self._render_order += 1
        item = {
            "id": item_id,
            "label": label,
            "source_type": source_type,
            "tokens": tokens,
            "content": text,
            "metadata": metadata or {},
            "render_order": render_order,
        }
        self._items[category_id].append(item)


def _metric_token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _public_categories(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    categories: list[dict[str, Any]] = []
    seen_category_ids: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            return None
        if set(item) - _PUBLIC_CATEGORY_KEYS:
            return None
        category_id = item.get("id")
        tokens = _metric_token_count(item.get("tokens"))
        label = item.get("label")
        if not isinstance(category_id, str) or category_id not in _CATEGORY_LABELS:
            return None
        if label != _CATEGORY_LABELS[category_id]:
            return None
        if tokens is None:
            return None
        if category_id in seen_category_ids:
            return None
        seen_category_ids.add(category_id)
        clean = {
            "id": category_id,
            "label": _CATEGORY_LABELS[category_id],
            "tokens": tokens,
        }
        if "item_count" in item:
            item_count = _metric_token_count(item.get("item_count"))
            if item_count is None:
                return None
            clean["item_count"] = item_count
        categories.append(clean)
    categories.sort(key=lambda category: _CATEGORY_ORDER.index(category["id"]))
    return categories


def _context_usage_input_tokens(metrics: dict[str, Any]) -> int | None:
    primary_input_tokens = _metric_token_count(metrics.get("primary_input_tokens"))
    if primary_input_tokens is not None and primary_input_tokens > 0:
        return primary_input_tokens
    return None


def _context_usage_window_tokens(metrics: dict[str, Any], raw_summary: dict[str, Any]) -> int | None:
    primary_context_window = _metric_token_count(metrics.get("primary_context_window_size"))
    if primary_context_window is not None and primary_context_window > 0:
        return primary_context_window
    summary_context_window = _metric_token_count(raw_summary.get("context_window_tokens"))
    return summary_context_window if summary_context_window is not None and summary_context_window > 0 else None


def _reconcile_public_categories(categories: list[dict[str, Any]], input_tokens: int) -> list[dict[str, Any]]:
    allocated_tokens = _allocate_tokens([category["tokens"] for category in categories], input_tokens)
    reconciled = []
    for category, tokens in zip(categories, allocated_tokens, strict=True):
        reconciled_category = dict(category)
        reconciled_category["tokens"] = tokens
        reconciled.append(reconciled_category)
    return reconciled


def _reconcile_detail_categories(categories: list[dict[str, Any]], input_tokens: int) -> list[dict[str, Any]]:
    allocated_category_tokens = _allocate_tokens([category["tokens"] for category in categories], input_tokens)
    reconciled = []
    for category, category_tokens in zip(categories, allocated_category_tokens, strict=True):
        reconciled_category = dict(category)
        reconciled_category["tokens"] = category_tokens
        reconciled_items = []
        allocated_item_tokens = _allocate_tokens(
            [item["tokens"] for item in category["items"]],
            category_tokens,
        )
        for item, item_tokens in zip(category["items"], allocated_item_tokens, strict=True):
            reconciled_item = dict(item)
            reconciled_item["tokens"] = item_tokens
            reconciled_items.append(reconciled_item)
        reconciled_category["items"] = reconciled_items
        reconciled.append(reconciled_category)
    return reconciled


def _ordered_context_items(categories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items = [item for category in categories for item in category["items"]]
    return [dict(item) for item in sorted(items, key=lambda item: item["render_order"])]


def _allocate_tokens(weights: list[int], total_tokens: int) -> list[int]:
    if not weights:
        return []
    if total_tokens <= 0:
        return [0 for _weight in weights]
    weight_total = sum(weight for weight in weights if weight > 0)
    if weight_total <= 0:
        return [0 for _weight in weights]

    allocations = []
    allocated_total = 0
    for index, weight in enumerate(weights):
        if weight <= 0:
            allocations.append({"index": index, "tokens": 0, "remainder": 0})
            continue
        scaled = weight * total_tokens
        tokens = scaled // weight_total
        remainder = scaled % weight_total
        allocated_total += tokens
        allocations.append({"index": index, "tokens": tokens, "remainder": remainder})

    remaining = total_tokens - allocated_total
    if remaining > 0:
        for allocation in sorted(allocations, key=lambda item: (-item["remainder"], item["index"]))[:remaining]:
            allocation["tokens"] += 1

    return [allocation["tokens"] for allocation in sorted(allocations, key=lambda item: item["index"])]


def _message_role(message: dict[str, Any]) -> str:
    role = message.get("role")
    value = getattr(role, "value", role)
    return value if isinstance(value, str) else "message"


def _message_identity_metadata(message: dict[str, Any], *, index: int) -> dict[str, Any]:
    metadata: dict[str, Any] = {"message_index": index}
    role = _message_role(message)
    identity_keys = {"tool_call_id", "tool_use_id", "call_id"}
    present_identity_keys = identity_keys.intersection(message)
    if role == "tool":
        if present_identity_keys - {"tool_call_id"}:
            raise ValueError("Context message has conflicting tool-result identity fields")
        identity = message.get("tool_call_id")
        if identity is not None and (not isinstance(identity, str) or not identity or identity != identity.strip()):
            raise ValueError("Context tool_call_id must be a non-empty string")
        if identity is not None:
            metadata["tool_call_id"] = identity
    elif present_identity_keys:
        raise ValueError("Context message has an identity without a canonical tool role")

    if role == "assistant" and "tool_calls" in message:
        raw_tool_calls = message["tool_calls"]
        if not isinstance(raw_tool_calls, list):
            raise ValueError("Context assistant tool_calls must be a list")
        call_ids: list[str] = []
        for tool_call in raw_tool_calls:
            call_id = tool_call.get("id") if isinstance(tool_call, dict) else None
            if not isinstance(call_id, str) or not call_id or call_id != call_id.strip() or call_id in call_ids:
                raise ValueError("Context assistant tool call IDs must be unique non-empty strings")
            call_ids.append(call_id)
        metadata["_assistant_tool_call_ids"] = call_ids
    return metadata


def _message_text(message: dict[str, Any]) -> str:
    parts: list[str] = []
    content = message.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
    elif content is not None:
        parts.append(_json_text(content))
    if isinstance(message.get("tool_calls"), list):
        parts.append(_json_text(message["tool_calls"]))
    return "\n\n".join(part for part in parts if part)


def context_usage_value_contains_sensitive_data(value: Any) -> bool:
    """Detect credentials in exact structured values or JSON-encoded strings without rewriting them."""
    pending = [(value, 0)]
    nodes = 0
    while pending:
        current, depth = pending.pop()
        nodes += 1
        if depth > _CONTEXT_PRIVACY_SCAN_MAX_DEPTH or nodes > _CONTEXT_PRIVACY_SCAN_MAX_NODES:
            return True
        if isinstance(current, str):
            if redact_text(current, max_chars=max(1, len(current))) != current:
                return True
            if not current.lstrip().startswith(("{", "[", '"')):
                continue
            try:
                decoded = json.loads(current)
            except json.JSONDecodeError:
                continue
            except RecursionError:
                return True
            if decoded != current:
                pending.append((decoded, depth + 1))
        elif isinstance(current, dict):
            for key, item in current.items():
                if is_sensitive_key(key):
                    return True
                pending.append((item, depth + 1))
        elif isinstance(current, (list, tuple)):
            pending.extend((item, depth + 1) for item in current)
    return False


def _message_contains_sensitive_data(message: dict[str, Any]) -> bool:
    """Inspect structured and JSON-encoded request values before flattening them for detail display."""
    return any(context_usage_value_contains_sensitive_data(value) for value in message.values())


def _xml_sections(text: str) -> list[dict[str, Any]]:
    sections = []
    for match in _PROMPT_BLOCK_RE.finditer(text):
        sections.append(
            {
                "tag": match.group("tag"),
                "text": match.group(0),
                "span": match.span(),
            }
        )
    return _non_overlapping_sections(sections)


def _non_overlapping_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    last_end = -1
    for section in sections:
        start, end = section["span"]
        if start < last_end:
            continue
        result.append(section)
        last_end = end
    return result


def _system_section_classification(tag: str) -> tuple[str, str]:
    if tag in _SESSION_CONTEXT_TAGS:
        return "session_context", "session_context"
    classification = _SURFACE_CLASSIFICATIONS.get(tag)
    if classification is not None:
        return classification
    if tag in _SYSTEM_INSTRUCTION_TAGS:
        return "instructions", "system_message"
    return "prompt_blocks", "prompt_block"


def _tool_label(tool_def: dict[str, Any]) -> str | None:
    function = tool_def.get("function")
    if isinstance(function, dict) and isinstance(function.get("name"), str):
        return function["name"]
    if isinstance(tool_def.get("name"), str):
        return tool_def["name"]
    return None


def _count_tokens(model: str, text: str) -> int:
    try:
        tokens = usage_helpers.count_local_tokens(model=model, text=text)
    except Exception as exc:  # noqa: BLE001 - diagnostics should never block a response
        raise RuntimeError(f"Context usage token count failed for model={model}: {exc}") from exc
    if tokens > 0:
        return tokens
    raise RuntimeError(f"Context usage token count returned {tokens} for model={model}")


def _model_context_window(model: str) -> int | None:
    try:
        return get_model_context_window(model)
    except Exception as exc:  # noqa: BLE001 - diagnostics can fall back without a context-window hint
        logger.debug(
            "Context usage model window lookup failed",
            event="context_usage.model_window_lookup_failed",
            data={"model": model, **exception_log_data(exc)},
            exc_info=True,
        )
        return None


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def _humanize_label(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").strip().title() or "Context"
