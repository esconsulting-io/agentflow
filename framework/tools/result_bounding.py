"""Path-preserving tool-result bounding with an explicit truncation manifest.

Every tool result reaches the model through this module, whatever produced it
(native, custom, or MCP tools and sub-agents). A result that does not fit the
budget becomes a ``tool_result_truncated_preview`` envelope that names each cut
by path and points at ``get_cached_result``, which pages through or searches the
stored full value with the same paths.

Long keys use ``path_indices`` instead: integers select sorted object keys or
list positions, and a final ``"key"`` selects the object key's name. Even keys
larger than a page can therefore be recovered as paged text. Object pages
count such omitted entries in ``returned_keys`` and provide their locators.

Bounding happens twice. Serialization bounds to ``STORED_RESULT_MAX_CHARS`` so
rendered history and its cache stay model-agnostic. Each LLM request then fits
tool messages to that model's budget. Both steps are pure functions of their
input and budget, so a live tool message and its rebuild render the same bytes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import re
from typing import Annotated, Any, Literal

from pydantic import Field

from framework.execution_contract import CACHED_TOOL_RESULT_KEY
from framework.llm.model_registry import get_model_context_window
from framework.logging.enhanced_logger import get_logger
from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY, ChildNoticeResult
from framework.utils.serialization import safe_json_serialize

logger = get_logger()

TOOL_RESULT_CONTEXT_FRACTION = 0.10
STORED_RESULT_MAX_CHARS = 400_000
MAX_RESULT_DEPTH = 12
MAX_MANIFEST_ENTRIES = 25
# Room for page/envelope metadata so a fitted page is never trimmed again.
RESULT_PAGE_OVERHEAD_CHARS = 1_500
# Keep emitted selectors small enough to fit the manifest, independently of JSON key length.
MAX_DISPLAY_PATH_CHARS = 256
SEARCH_SNIPPET_CONTEXT_CHARS = 80
SEARCH_ITEM_PREVIEW_CHARS = 400
SEARCH_MAX_MATCHED_VALUES = 5
SEARCH_MATCHED_VALUES_CHARS = 500
ResultPathIndex = Annotated[int, Field(strict=True, ge=0)] | Literal["key"]

TRUNCATED_TOOL_RESULT_TYPE = "tool_result_truncated_preview"
TRUNCATED_TOOL_RESULT_SCHEMA_VERSION = 2
_IDENTIFIER_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PATH_TOKEN = re.compile(r'\.?([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]|\[("(?:[^"\\]|\\.)*")\]')


class ToolResultBudgetUnavailable(ValueError):
    """The receiving model could not be measured safely."""


def tool_result_budget_tokens(model: str) -> int:
    """One result may use at most 10% of the receiving model's context."""
    context_window = get_model_context_window(model)
    if context_window is None:
        raise ToolResultBudgetUnavailable(f"No context window registered for tool-result model {model!r}")
    return int(context_window * TOOL_RESULT_CONTEXT_FRACTION)


def count_tool_message_tokens(message: dict[str, Any], *, model: str) -> int:
    """Use the existing local model-aware estimator; never accept an unavailable zero count."""
    from framework.agents.conversation_memory import (  # noqa: PLC0415  # LAYER-1: cycle via framework.agents.conversation_memory
        _count_message_tokens,
    )

    tokens = _count_message_tokens([message], model)
    if tokens <= 0:
        raise ToolResultBudgetUnavailable(f"Token counting is unavailable for tool-result model {model!r}")
    return tokens


def child_path(base: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{base}[{key}]"
    if _IDENTIFIER_KEY.fullmatch(key):
        return f"{base}.{key}" if base else key
    return f"{base}[{json.dumps(key, ensure_ascii=False)}]"


def parse_result_path(path: str) -> list[str | int]:
    """Parse ``items[3].text`` / ``["odd key"]`` paths emitted by ``child_path``."""
    tokens: list[str | int] = []
    position = 0
    while position < len(path):
        match = _PATH_TOKEN.match(path, position)
        if match is None or (position == 0 and match.group(0).startswith(".")):
            raise ValueError(f"Invalid result path {path!r} at character {position}")
        name, index, quoted = match.groups()
        if name is not None:
            tokens.append(name)
        elif index is not None:
            tokens.append(int(index))
        else:
            tokens.append(json.loads(quoted))
        position = match.end()
    return tokens


def _resolve_named_path(value: Any, path: str) -> tuple[Any, list[ResultPathIndex]]:
    current: Any = value
    walked = ""
    indices: list[ResultPathIndex] = []
    for token in parse_result_path(path):
        if isinstance(token, int):
            if not isinstance(current, list):
                raise LookupError(f"{walked or 'result'} is not a list; cannot index [{token}]")
            if token >= len(current):
                raise LookupError(f"{walked or 'result'} has {len(current)} items; index {token} is out of range")
            indices.append(token)
            current = current[token]
        else:
            if not isinstance(current, dict):
                raise LookupError(f"{walked or 'result'} is not an object; cannot read key {token!r}")
            if token not in current:
                available = ", ".join(sorted(str(key) for key in current)[:20])
                raise LookupError(f"{walked or 'result'} has no key {token!r}. Keys: {available}")
            indices.append(sorted(current).index(token))
            current = current[token]
        walked = child_path(walked, token)
    return current, indices


def _resolve_index_path(value: Any, indices: list[ResultPathIndex]) -> Any:
    current = value
    selected_key: str | None = None
    for position, index in enumerate(indices):
        if index == "key":
            if selected_key is None or position != len(indices) - 1:
                raise ValueError("'key' must be the final selector immediately after an object entry")
            return selected_key
        if type(index) is not int or index < 0:
            raise ValueError("path_indices accepts non-negative integers and a final 'key'")
        if not isinstance(current, (dict, list)) or index >= len(current):
            raise LookupError(f"path_indices entry {position} does not select a stored collection entry")
        selected_key = sorted(current)[index] if isinstance(current, dict) else None
        current = current[selected_key if selected_key is not None else index]
    return current


def _locator(path: str | None, indices: list[ResultPathIndex]) -> dict[str, Any]:
    if path is not None and len(path) <= MAX_DISPLAY_PATH_CHARS:
        return {"path": path}
    return {"path_indices": indices}


@dataclass
class _Bounding:
    remaining: int
    truncations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def truncated(self) -> bool:
        return bool(self.truncations)


def _scalar_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _omitted_entry(path: str | None, value: Any, indices: list[ResultPathIndex]) -> dict[str, Any]:
    """Describe a value left out entirely, so the model knows it exists and how large it is."""
    if isinstance(value, list):
        return {**_locator(path, indices), "kind": "list", "shown": 0, "total": len(value)}
    if isinstance(value, str):
        return {**_locator(path, indices), "kind": "text", "shown_chars": 0, "total_chars": len(value)}
    if isinstance(value, dict):
        return {**_locator(path, indices), "kind": "object", "shown_keys": 0, "total_keys": len(value)}
    return {**_locator(path, indices), "kind": "value"}


def _bound(
    value: Any,
    state: _Bounding,
    path: str | None,
    depth: int,
    indices: list[ResultPathIndex],
    root_keys: list[str] | None = None,
) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        if _scalar_chars(value) > state.remaining:
            state.remaining -= 4
            state.truncations.append(_omitted_entry(path, value, indices))
            return None
        state.remaining -= _scalar_chars(value)
        return value
    if isinstance(value, str):
        cost = _scalar_chars(value)
        if cost <= state.remaining:
            state.remaining -= cost
            return value
        low, high = 0, min(len(value), max(0, state.remaining - 2))
        while low < high:
            middle = (low + high + 1) // 2
            if _scalar_chars(value[:middle]) <= state.remaining:
                low = middle
            else:
                high = middle - 1
        shown = low
        state.remaining -= _scalar_chars(value[:shown])
        state.truncations.append(
            {**_locator(path, indices), "kind": "text", "shown_chars": shown, "total_chars": len(value)}
        )
        return value[:shown]
    if depth >= MAX_RESULT_DEPTH:
        state.remaining -= 4
        state.truncations.append({**_locator(path, indices), "kind": "depth"})
        return None
    if isinstance(value, dict):
        state.remaining -= 2  # Opening and closing braces.
        output: dict[str, Any] = {}
        # Short scalars (ids, types, statuses) first, then long scalars, then containers.
        # Persisted JSONB loses key order; a content-determined walk keeps live and
        # replayed previews identical.
        items = sorted(value.items(), key=lambda item: str(item[0]))
        key_indices = {
            key: index for index, key in enumerate(root_keys if root_keys is not None else [key for key, _ in items])
        }
        scalars = sorted(
            (item for item in items if not isinstance(item[1], (dict, list))),
            key=lambda item: (_scalar_chars(item[1]), str(item[0])),
        )
        ordered = scalars + [item for item in items if isinstance(item[1], (dict, list))]
        for position, (key, item) in enumerate(ordered):
            key_cost = _scalar_chars(str(key)) + 2 + (2 if output else 0)
            # Every JSON value can occupy at least four characters (null).
            if state.remaining < key_cost + 4:
                state.truncations.extend(
                    _omitted_entry(
                        child_path(path, str(omitted_key)) if path is not None else None,
                        omitted_item,
                        [*indices, key_indices[omitted_key]],
                    )
                    for omitted_key, omitted_item in ordered[position:]
                )
                break
            state.remaining -= key_cost
            output[str(key)] = _bound(
                item,
                state,
                child_path(path, str(key)) if path is not None else None,
                depth + 1,
                [*indices, key_indices[key]],
            )
        return output
    if isinstance(value, list):
        state.remaining -= 2  # Opening and closing brackets.
        output_list: list[Any] = []
        for index, item in enumerate(value):
            # Whole items only. An oversized first record is retrieved by its path,
            # rather than presented as a partial record or a sliced identifier.
            separator_cost = 2 if index else 0
            if state.remaining < separator_cost + 4 or len(dumps_tool_message(item)) + separator_cost > state.remaining:
                state.truncations.append(
                    {**_locator(path, indices), "kind": "list", "shown": index, "total": len(value)}
                )
                break
            state.remaining -= separator_cost
            output_list.append(
                _bound(item, state, child_path(path, index) if path is not None else None, depth + 1, [*indices, index])
            )
        return output_list
    raise TypeError(f"Unsupported JSON tool-result value: {type(value).__name__}")


def bound_result(
    value: Any,
    *,
    budget_chars: int,
    base_path: str | None = "",
    base_indices: list[ResultPathIndex] | None = None,
    root_keys: list[str] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    """Return ``value`` trimmed to ``budget_chars`` and the cuts, keyed by path from ``base_path``."""
    if budget_chars < 4:
        raise ValueError("A tool-result budget must fit at least a JSON null (4 characters)")
    state = _Bounding(remaining=budget_chars)
    # Normalize once before sizing whole list items. Keep the depth guard at
    # this module's boundary so every structural cut still gets a manifest path.
    jsonable = safe_json_serialize(value, max_depth=MAX_RESULT_DEPTH)
    return _bound(
        jsonable, state, base_path, 0, base_indices if base_indices is not None else [], root_keys
    ), state.truncations


def _manifest(truncations: list[dict[str, Any]]) -> dict[str, Any]:
    # Ordinal locators always restart the selected value. A stored preview can omit
    # earlier object keys, so refitting it cannot derive original ordinal cursors.
    entries = [
        {"path_indices": entry["path_indices"], "kind": "value"} if "path_indices" in entry else entry
        for entry in truncations[:MAX_MANIFEST_ENTRIES]
    ]
    # Paths can themselves be long; a count limit alone does not bound metadata.
    while entries and len(dumps_tool_message(entries)) > RESULT_PAGE_OVERHEAD_CHARS // 2:
        entries = entries[:-1]
    manifest: dict[str, Any] = {"truncations": entries}
    if len(truncations) > len(entries):
        manifest["truncations_omitted"] = len(truncations) - len(entries)
    return manifest


def retrieval_hint(cache_id: str, *, source: str | None = None, view: str = "result") -> dict[str, Any]:
    hint: dict[str, Any] = {
        "tool": "get_cached_result",
        "cache_id": cache_id,
        "how": (
            "Use path with offset=shown or start_char=shown_chars. Enumerate sorted object keys from offset=0. "
            "For path_indices, restart at zero: integers select sorted keys/list positions; final 'key' reads "
            "the key name. Follow next_offset or next_start_char until null."
        ),
    }
    if view != "result":
        hint["view"] = view
    if source is not None:
        hint["source"] = source
    return hint


def _truncation_reason(budget_chars: int) -> str:
    return (
        f"The full result is larger than the {budget_chars}-character tool-result budget; "
        "preview holds the beginning of each truncated value."
    )


def truncated_envelope(
    *,
    preview: Any,
    truncations: list[dict[str, Any]],
    budget_chars: int,
    tool_name: str | None,
    tool_call_id: str | None,
    retrieval_source: str | None,
    retrieval_view: str = "result",
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "tool_result_type": TRUNCATED_TOOL_RESULT_TYPE,
        "tool_result_schema_version": TRUNCATED_TOOL_RESULT_SCHEMA_VERSION,
        "tool_result_truncated": True,
        "reason": _truncation_reason(budget_chars),
        "budget_chars": budget_chars,
        "tool_name": tool_name,
        "preview": preview,
        **_manifest(truncations),
    }
    if tool_call_id:
        envelope["retrieval"] = retrieval_hint(tool_call_id, source=retrieval_source, view=retrieval_view)
    else:
        envelope["retrieval_unavailable"] = "This result has no tool call id, so the full value cannot be retrieved."
    return envelope


def _is_envelope(value: Any) -> bool:
    if not (
        isinstance(value, dict)
        and value.get("tool_result_type") == TRUNCATED_TOOL_RESULT_TYPE
        and value.get("tool_result_schema_version") == TRUNCATED_TOOL_RESULT_SCHEMA_VERSION
        and value.keys()
        <= {
            "tool_result_type",
            "tool_result_schema_version",
            "tool_result_truncated",
            "reason",
            "budget_chars",
            "budget_tokens",
            "tool_name",
            "preview",
            "truncations",
            "truncations_omitted",
            "retrieval",
            "retrieval_unavailable",
            "artifact_ids",
        }
        and "preview" in value
        and isinstance(value.get("truncations"), list)
        and ("artifact_ids" not in value or isinstance(value["preview"], dict))
    ):
        return False
    count_fields = {
        "list": ("shown", "total"),
        "text": ("shown_chars", "total_chars"),
        "object": ("shown_keys", "total_keys"),
        "depth": (),
        "value": (),
    }
    return all(
        isinstance(entry, dict)
        and (
            isinstance(entry.get("path"), str)
            or (
                isinstance(entry.get("path_indices"), list)
                and all(type(index) is int and index >= 0 for index in entry["path_indices"])
            )
        )
        and isinstance(entry.get("kind"), str)
        and entry["kind"] in count_fields
        and all(type(entry.get(key)) is int for key in count_fields[entry["kind"]])
        for entry in value["truncations"]
    )


def _merge_truncations(stored: list[dict[str, Any]], refit: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Report each cut against the original value, not the stored preview."""
    shown_field = {"list": "shown", "text": "shown_chars", "object": "shown_keys"}

    def key(entry: dict[str, Any]) -> tuple[str, str]:
        return dumps_tool_message({k: entry[k] for k in ("path", "path_indices") if k in entry}), entry["kind"]

    by_path = {key(entry): dict(entry) for entry in stored}
    for entry in refit:
        if "path_indices" in entry:
            # Indices here address the partial preview, not the complete stored
            # object. Advertise root enumeration rather than a potentially wrong entry.
            entry = {"path_indices": [], "kind": "value"}
        original = by_path.setdefault(key(entry), dict(entry))
        shown = shown_field.get(entry["kind"])
        if shown is not None:
            original[shown] = min(original[shown], entry[shown])
    return sorted(by_path.values(), key=key)


def dumps_tool_message(payload: Any) -> str:
    """Sorted keys make the live message and its JSONB rebuild the same bytes."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def fit_tool_message_content(
    content: str,
    *,
    budget_chars: int,
    tool_call_id: str | None,
    tool_name: str | None,
    retrieval_view: str = "result",
    budget_tokens: int | None = None,
    count_tokens: Callable[[str], int] | None = None,
) -> str:
    """Fit one serialized tool message to a model's budget; content that fits is returned unchanged."""

    def measured_tokens(value: str) -> int:
        if count_tokens is None:
            return 0
        tokens = count_tokens(value)
        if tokens <= 0:
            raise ToolResultBudgetUnavailable("Tool-result token counting must return a positive count")
        return tokens

    if (budget_tokens is None) != (count_tokens is None):
        raise ValueError("A token budget and token counter must be supplied together")
    if len(content) <= budget_chars and (budget_tokens is None or measured_tokens(content) <= budget_tokens):
        return content
    parsed: Any
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        parsed = content
    stored_envelope = parsed if _is_envelope(parsed) else None
    value = stored_envelope["preview"] if stored_envelope is not None else parsed
    artifact_ids = parsed.get("artifact_ids") if isinstance(parsed, dict) else None
    if artifact_ids is not None and stored_envelope is None:
        value = {key: item for key, item in value.items() if key != "artifact_ids"}
    preview_budget = max(4, budget_chars - min(RESULT_PAGE_OVERHEAD_CHARS, budget_chars // 2))
    while True:
        cuts: list[dict[str, Any]] = []
        preview_chars = preview_budget
        if artifact_ids is not None:
            visible_ids, cuts = bound_result(
                artifact_ids, budget_chars=max(4, preview_budget - 4), base_path="artifact_ids"
            )
            preview_chars -= len(dumps_tool_message(visible_ids))
        preview, preview_cuts = bound_result(
            value,
            budget_chars=max(4, preview_chars),
            root_keys=sorted(parsed) if artifact_ids is not None and stored_envelope is None else None,
        )
        cuts.extend(preview_cuts)
        if stored_envelope is not None:
            cuts = _merge_truncations(stored_envelope["truncations"], cuts)
        envelope = truncated_envelope(
            preview=preview,
            truncations=cuts,
            budget_chars=budget_chars,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            retrieval_source=None,
            retrieval_view=retrieval_view,
        )
        if budget_tokens is not None:
            envelope["budget_tokens"] = budget_tokens
            envelope["reason"] = (
                f"The result was shortened to fit the {budget_tokens}-token tool-result budget "
                "and stored-message character ceiling."
            )
        if artifact_ids is not None:
            envelope["artifact_ids"] = visible_ids
        if stored_envelope is not None:
            for key in ("retrieval", "retrieval_unavailable", "truncations_omitted"):
                if key in stored_envelope:
                    if key == "truncations_omitted":
                        envelope[key] = envelope.get(key, 0) + stored_envelope[key]
                    else:
                        envelope[key] = stored_envelope[key]
        encoded = dumps_tool_message(envelope)
        overflow = len(encoded) - budget_chars
        tokens = measured_tokens(encoded) if budget_tokens is not None else 0
        if overflow <= 0 and (budget_tokens is None or tokens <= budget_tokens):
            return encoded
        if preview_budget == 4:
            raise ValueError("Tool-result metadata exceeds the model tool-result budget")
        next_budget = preview_budget - max(1, overflow)
        if budget_tokens is not None and tokens > budget_tokens:
            next_budget = min(next_budget, int(min(preview_budget, len(encoded)) * budget_tokens / tokens * 0.9))
        preview_budget = max(4, next_budget)


def _collection_offset(
    target: list[Any] | dict[str, Any], *, path: str | None, offset: int | None, start_char: int | None
) -> int:
    if start_char is not None:
        raise ValueError(f"{path or 'result'} is a collection; use offset/limit, not start_char")
    start = offset or 0
    if start > len(target) or (start == len(target) and target):
        raise ValueError(f"offset {start} is past the end of {path or 'result'} ({len(target)} entries)")
    return start


def _text_start_char(
    target: str, *, path: str | None, offset: int | None, limit: int | None, start_char: int | None
) -> int:
    if offset is not None or limit is not None:
        raise ValueError(f"{path or 'result'} is not a collection; offset/limit apply only to lists and objects")
    start = start_char or 0
    if start > len(target) or (start == len(target) and target):
        raise ValueError(f"start_char {start} is past the end of {path or 'result'} ({len(target)} characters)")
    return start


def _fit_page(
    build: Callable[[int], dict[str, Any]],
    *,
    budget_chars: int,
    budget_tokens: int | None = None,
    count_tokens: Callable[[str], int] | None = None,
) -> dict[str, Any]:
    """Shrink the inner budget until the complete page, metadata included, fits the character and token budgets."""
    if (budget_tokens is None) != (count_tokens is None):
        raise ValueError("A token budget and token counter must be supplied together")
    page_budget = max(4, budget_chars - RESULT_PAGE_OVERHEAD_CHARS)
    while True:
        page = build(page_budget)
        encoded = dumps_tool_message(page)
        overflow = len(encoded) - budget_chars
        tokens = count_tokens(encoded) if count_tokens is not None else 0
        if count_tokens is not None and tokens <= 0:
            raise ToolResultBudgetUnavailable("Tool-result token counting must return a positive count")
        if overflow <= 0 and (budget_tokens is None or tokens <= budget_tokens):
            return page
        if page_budget == 4:
            raise ValueError("Tool-result page metadata exceeds the model tool-result budget")
        next_budget = page_budget - max(1, overflow)
        if budget_tokens is not None and tokens > budget_tokens:
            next_budget = min(next_budget, int(min(page_budget, len(encoded)) * budget_tokens / tokens * 0.9))
        page_budget = max(4, next_budget)


def _resolve_target(
    value: Any, *, path: str, path_indices: list[ResultPathIndex] | None
) -> tuple[Any, str | None, list[ResultPathIndex]]:
    """The addressed value, its display path (``None`` when addressed by indices), and its indices."""
    if path_indices is not None:
        if path:
            raise ValueError("Pass either path or path_indices, not both")
        return _resolve_index_path(value, path_indices), None, path_indices
    target, indices = _resolve_named_path(value, path)
    return target, path, indices


def _result_page(
    target: Any,
    *,
    path: str | None,
    indices: list[ResultPathIndex],
    page_budget: int,
    offset: int | None,
    limit: int | None,
    start_char: int | None,
) -> dict[str, Any]:
    """One budget-sized page of the stored value at ``path``."""
    if isinstance(target, (list, dict)):
        start = _collection_offset(target, path=path, offset=offset, start_char=start_char)
        # JSONB may reorder object fields. Key order must stay stable across storage and retrieval.
        keys = sorted(target) if isinstance(target, dict) else None
        end = len(target) if limit is None else min(len(target), start + limit)
        items: list[Any] = []
        truncations: list[dict[str, Any]] = []
        omitted_keys = 0
        remaining = page_budget - 2
        for index in range(start, end):
            key = keys[index] if keys is not None else index
            item = target[key]
            overhead = (2 if items else 0) + (len(dumps_tool_message(key)) + 2 if keys is not None else 0)
            allocation = remaining - overhead
            cost = len(dumps_tool_message(item)) + overhead
            if items and (cost > remaining or allocation < 4):
                end = index
                break
            if allocation < 4:
                # Even a key name can exceed the page budget. Count the entry as
                # visited and supply its compact locator, without copying that key.
                truncations.append(_omitted_entry(None, item, [*indices, index]))
                omitted_keys = 1
                end = index + 1
                break
            bounded, cuts = bound_result(
                item,
                budget_chars=allocation,
                base_path=child_path(path, key) if path is not None else None,
                base_indices=[*indices, index],
            )
            items.append(bounded)
            truncations.extend(cuts)
            remaining -= min(cost, remaining)
            if cuts:
                end = index + 1
                break
        page = {
            **_locator(path, indices),
            "offset": start,
            "next_offset": end if end < len(target) else None,
            **(_manifest(truncations) if truncations else {}),
        }
        if keys is not None:
            return {
                **page,
                "kind": "object",
                "total_keys": len(target),
                "returned_keys": len(items) + omitted_keys,
                "value": dict(zip(keys[start : start + len(items)], items, strict=True)),
            }
        return {**page, "kind": "list", "total_items": len(target), "returned_items": len(items), "items": items}
    if isinstance(target, str):
        start = _text_start_char(target, path=path, offset=offset, limit=limit, start_char=start_char)
        chunk, _cuts = bound_result(target[start:], budget_chars=page_budget)
        if not chunk and start < len(target):
            raise ValueError("Tool-result page budget cannot fit the next text character")
        end = start + len(chunk)
        return {
            **_locator(path, indices),
            "kind": "text",
            "total_chars": len(target),
            "start_char": start,
            "text": chunk,
            "next_start_char": end if end < len(target) else None,
        }
    if offset is not None or limit is not None:
        raise ValueError(f"{path or 'result'} is not a collection; offset/limit apply only to lists and objects")
    if start_char is not None:
        raise ValueError(f"{path or 'result'} is not text; start_char applies only to text")
    bounded, truncations = bound_result(target, budget_chars=page_budget, base_path=path, base_indices=indices)
    return {
        **_locator(path, indices),
        "kind": "value",
        "value": bounded,
        **(_manifest(truncations) if truncations else {}),
    }


def result_page(
    value: Any,
    *,
    cache_id: str,
    path: str,
    budget_chars: int,
    offset: int | None,
    limit: int | None,
    start_char: int | None,
    path_indices: list[ResultPathIndex] | None = None,
    budget_tokens: int | None = None,
    count_tokens: Callable[[str], int] | None = None,
    retrieval_view: str = "result",
) -> dict[str, Any]:
    """Fit a complete retrieval page, including its source ID and continuation metadata."""
    target, display_path, indices = _resolve_target(value, path=path, path_indices=path_indices)

    def build(page_budget: int) -> dict[str, Any]:
        page = _result_page(
            target,
            path=display_path,
            indices=indices,
            page_budget=page_budget,
            offset=offset,
            limit=limit,
            start_char=start_char,
        )
        return {"cache_id": cache_id, **({"view": retrieval_view} if retrieval_view != "result" else {}), **page}

    return _fit_page(build, budget_chars=budget_chars, budget_tokens=budget_tokens, count_tokens=count_tokens)


def _next_hit_fits(hit: dict[str, Any], *, separator: int, remaining: int, returned: int) -> bool:
    """Whether ``hit`` fits the page room left; a first hit that cannot fit is an error, never an overrun."""
    if len(dumps_tool_message(hit)) + separator <= remaining:
        return True
    if returned:
        return False
    raise ValueError("Tool-result page budget cannot fit the next search match")


def _search_text(target: str, pattern: re.Pattern[str], *, start: int, page_budget: int) -> dict[str, Any]:
    matches: list[dict[str, Any]] = []
    remaining = page_budget - 2
    next_start_char: int | None = None
    line = target.count("\n", 0, start) + 1
    line_counted_to = start
    for match in pattern.finditer(target, start):
        line += target.count("\n", line_counted_to, match.start())
        line_counted_to = match.start()
        line_start = target.rfind("\n", 0, match.start()) + 1
        line_end = target.find("\n", match.end())
        snippet_start = max(line_start, match.start() - SEARCH_SNIPPET_CONTEXT_CHARS)
        snippet_end = min(len(target) if line_end == -1 else line_end, match.end() + SEARCH_SNIPPET_CONTEXT_CHARS)
        separator = 2 if matches else 0
        hit = {
            "start_char": match.start(),
            "line": line,
            "snippet_start_char": snippet_start,
            "snippet": target[snippet_start:snippet_end],
        }
        if not _next_hit_fits(hit, separator=separator, remaining=remaining, returned=len(matches)):
            next_start_char = match.start()
            break
        matches.append(hit)
        remaining -= len(dumps_tool_message(hit)) + separator
    return {
        "kind": "text",
        "total_chars": len(target),
        "start_char": start,
        "total_matches": sum(1 for _ in pattern.finditer(target)),
        "returned_matches": len(matches),
        "matches": matches,
        "next_start_char": next_start_char,
    }


def _matching_values(
    value: Any, pattern: re.Pattern[str], path: str | None, indices: list[ResultPathIndex]
) -> list[dict[str, Any]]:
    """Locators of every scalar inside ``value`` whose text (strings raw, other scalars as JSON) matches."""
    if isinstance(value, dict):
        return [
            locator
            for position, key in enumerate(sorted(value))
            for locator in _matching_values(
                value[key], pattern, child_path(path, key) if path is not None else None, [*indices, position]
            )
        ]
    if isinstance(value, list):
        return [
            locator
            for index, item in enumerate(value)
            for locator in _matching_values(
                item, pattern, child_path(path, index) if path is not None else None, [*indices, index]
            )
        ]
    text = value if isinstance(value, str) else dumps_tool_message(value)
    return [_locator(path, indices)] if pattern.search(text) else []


def _bounded_matched_values(locators: list[dict[str, Any]]) -> dict[str, Any]:
    """At most ``SEARCH_MAX_MATCHED_VALUES`` locators in ``SEARCH_MATCHED_VALUES_CHARS``; the rest are counted."""
    shown = locators[:SEARCH_MAX_MATCHED_VALUES]
    while shown and len(dumps_tool_message(shown)) > SEARCH_MATCHED_VALUES_CHARS:
        shown = shown[:-1]
    bounded: dict[str, Any] = {"matched_values": shown}
    if len(locators) > len(shown):
        bounded["matched_values_omitted"] = len(locators) - len(shown)
    return bounded


def _search_list(
    target: list[Any],
    pattern: re.Pattern[str],
    *,
    path: str | None,
    indices: list[ResultPathIndex],
    start: int,
    limit: int | None,
    page_budget: int,
) -> dict[str, Any]:
    matching = [
        (index, located)
        for index, item in enumerate(target)
        if (
            located := _matching_values(
                item, pattern, child_path(path, index) if path is not None else None, [*indices, index]
            )
        )
    ]
    pending = [(index, located) for index, located in matching if index >= start]
    matches: list[dict[str, Any]] = []
    remaining = page_budget - 2
    next_offset: int | None = None
    for position, (index, located) in enumerate(pending):
        if limit is not None and position == limit:
            next_offset = index
            break
        separator = 2 if matches else 0
        preview, cuts = bound_result(target[index], budget_chars=SEARCH_ITEM_PREVIEW_CHARS)
        hit = {
            "index": index,
            **_locator(child_path(path, index) if path is not None else None, [*indices, index]),
            **_bounded_matched_values(located),
            "preview": preview,
            **({"preview_truncated": True} if cuts else {}),
        }
        if not _next_hit_fits(hit, separator=separator, remaining=remaining, returned=len(matches)):
            next_offset = index
            break
        matches.append(hit)
        remaining -= len(dumps_tool_message(hit)) + separator
    return {
        "kind": "list",
        "total_items": len(target),
        "offset": start,
        "total_matches": len(matching),
        "returned_matches": len(matches),
        "matches": matches,
        "next_offset": next_offset,
    }


def result_search(
    value: Any,
    *,
    cache_id: str,
    query: str,
    path: str,
    budget_chars: int,
    offset: int | None,
    limit: int | None,
    start_char: int | None,
    path_indices: list[ResultPathIndex] | None = None,
    budget_tokens: int | None = None,
    count_tokens: Callable[[str], int] | None = None,
) -> dict[str, Any]:
    """One budget-sized page of case-insensitive ``query`` matches in the text or list at the addressed value.

    Text yields each occurrence's ``start_char`` (a ``result_page`` cursor), line, and a line snippet. A list
    yields each matching item's index and locator, the locators of its matching scalars, and a bounded preview.
    ``next_start_char`` / ``next_offset`` resume at the first match not returned. Every match is bounded
    (snippet window, ``SEARCH_ITEM_PREVIEW_CHARS`` preview, ``SEARCH_MATCHED_VALUES_CHARS`` of locators) and
    budget-checked, so no page exceeds ``budget_chars``.
    """
    target, display_path, indices = _resolve_target(value, path=path, path_indices=path_indices)
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    if isinstance(target, str):
        start = _text_start_char(target, path=display_path, offset=offset, limit=limit, start_char=start_char)

        def search(page_budget: int) -> dict[str, Any]:
            return _search_text(target, pattern, start=start, page_budget=page_budget)

    elif isinstance(target, list):
        start = _collection_offset(target, path=display_path, offset=offset, start_char=start_char)

        def search(page_budget: int) -> dict[str, Any]:
            return _search_list(
                target, pattern, path=display_path, indices=indices, start=start, limit=limit, page_budget=page_budget
            )

    else:
        kind = "an object" if isinstance(target, dict) else "a scalar"
        raise ValueError(
            f"{display_path or 'result'} is {kind}; query searches text or a list, so pass the path of one "
            "(for example a truncation path)"
        )

    def build(page_budget: int) -> dict[str, Any]:
        return {"cache_id": cache_id, "query": query, **_locator(display_path, indices), **search(page_budget)}

    return _fit_page(build, budget_chars=budget_chars, budget_tokens=budget_tokens, count_tokens=count_tokens)


def fit_tool_message_to_model(
    message: dict[str, Any],
    *,
    model: str,
    count_tokens: Callable[[dict[str, Any]], int] | None = None,
    max_result_tokens: int | None = None,
) -> dict[str, Any]:
    """Return ``message`` as ``model`` receives it.

    A tool message is fitted to the model's token budget and the storage ceiling with local token counts; anything
    else is unchanged. A shortened authored summary keeps its ``view="summary"`` retrieval hint.
    """

    result = message.get(CHILD_NOTICE_RESULT_KEY)
    if result is not None:
        if message.get("role") != "user" or not isinstance(result, ChildNoticeResult):
            raise ValueError("Only a canonical child-notice result may use the internal result sidecar")
        fitted = fit_tool_message_to_model(
            result.tool_message(), model=model, count_tokens=count_tokens, max_result_tokens=max_result_tokens
        )
        return {**message, CHILD_NOTICE_RESULT_KEY: result.model_copy(update={"fitted_content": fitted["content"]})}
    content = message.get("content")
    if message.get("role") != "tool" or not isinstance(content, str):
        return message
    counter = (
        count_tokens
        if count_tokens is not None
        else lambda candidate: count_tool_message_tokens(candidate, model=model)
    )
    bounded = fit_tool_message_content(
        content,
        budget_chars=STORED_RESULT_MAX_CHARS,
        budget_tokens=(
            tool_result_budget_tokens(model)
            if max_result_tokens is None
            else min(tool_result_budget_tokens(model), max_result_tokens)
        ),
        count_tokens=lambda candidate: counter({**message, "content": candidate}),
        tool_call_id=message.get("tool_call_id"),
        tool_name=message.get("name"),
        retrieval_view="summary" if message.get(CACHED_TOOL_RESULT_KEY) else "result",
    )
    if bounded == content:
        return message
    return {**message, "content": bounded}


def fit_tool_messages_to_model(
    messages: list[dict[str, Any]],
    *,
    model: str,
    count_tokens: Callable[[dict[str, Any]], int] | None = None,
    max_result_tokens: int | None = None,
) -> list[dict[str, Any]]:
    """Fit complete tool messages using local model-aware token counts and the storage ceiling."""
    return [
        fit_tool_message_to_model(message, model=model, count_tokens=count_tokens, max_result_tokens=max_result_tokens)
        for message in messages
    ]
