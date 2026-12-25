"""Exact producer-owned citation slots, never arbitrary nested metadata keys."""

from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any, Literal

from agentflow_core.citations.handles import citation_handle, citation_handle_ordinal
from agentflow_core.utils.result_paths import parse_result_path

SourceKind = Literal["retrieval", "search_web", "get_url_context"]
SourcePath = tuple[str | int, ...]
_MISSING = object()


def _at(value: Any, path: SourcePath) -> Any:
    for token in path:
        # Separate branches narrow the token to the key type of the container it indexes.
        if isinstance(token, str) and isinstance(value, Mapping) and token in value:  # noqa: SIM114
            value = value[token]
        elif type(token) is int and isinstance(value, list) and 0 <= token < len(value):
            value = value[token]
        else:
            return _MISSING
    return value


def _preview(value: Any) -> tuple[Any, SourcePath]:
    prefix: SourcePath = ()
    while (
        isinstance(value, Mapping)
        and value.get("tool_result_type") == "tool_result_truncated_preview"
        and value.get("tool_result_schema_version") == 2
        and "preview" in value
    ):
        value = value["preview"]
        prefix += ("preview",)
    return value, prefix


def _canonical_paths(value: Any, kind: SourceKind, layout: Literal["natural", "model"]) -> list[SourcePath]:
    if not isinstance(value, Mapping):
        return []
    paths: list[SourcePath] = []
    if kind == "get_url_context":
        pages = value.get("pages")
        if isinstance(pages, list):
            paths.extend(
                ("pages", i, "cite")
                for i, page in enumerate(pages)
                if isinstance(page, Mapping) and page.get("status") == "ok"
            )
        return paths
    if kind == "search_web":
        sources = value.get("sources")
        if isinstance(sources, list):
            paths.extend(("sources", index, "cite") for index, _ in enumerate(sources))
        return paths
    results = value.get("results")
    if not isinstance(results, list):
        return []
    for index, hit in enumerate(results):
        if not isinstance(hit, Mapping):
            continue
        if layout == "natural":
            paths.append(("results", index, "chunk", "cite"))
            context = _at(hit, ("chunk", "context_chunks"))
            if isinstance(context, list):
                paths.extend(
                    ("results", index, "chunk", "context_chunks", neighbor, "cite")
                    for neighbor, _ in enumerate(context)
                )
        else:
            chunks = hit.get("chunks")
            if isinstance(chunks, list):
                paths.extend(("results", index, "chunks", chunk, "cite") for chunk, _ in enumerate(chunks))
    return paths


def citation_source_slots(
    value: Any,
    *,
    source_kind: SourceKind,
    slot_layout: Literal["natural", "model"],
    expected_slots: list[dict[str, Any]] | None = None,
) -> list[tuple[SourcePath, str]]:
    """Slots from a known producer layout or a server-proven cached page projection.

    Central preview envelopes preserve their source's paths; only their preview
    payload is evidence. Truncation manifests, locators and metadata are not.
    """
    if source_kind not in {"retrieval", "search_web", "get_url_context"} or slot_layout not in {"natural", "model"}:
        raise ValueError("Invalid citation source kind")
    payload, prefix = _preview(value)
    if expected_slots is None:
        candidates = [(path, None) for path in _canonical_paths(payload, source_kind, slot_layout)]
    else:
        if not isinstance(expected_slots, list):
            raise ValueError("Invalid cached citation slot provenance")
        candidates = []
        for entry in expected_slots:
            if not isinstance(entry, dict) or set(entry) != {"path", "ordinal"}:
                raise ValueError("Invalid cached citation slot provenance")
            path = entry["path"]
            if (
                not isinstance(path, list)
                or not path
                or any(not isinstance(token, str) and (type(token) is not int or token < 0) for token in path)
            ):
                raise ValueError("Invalid cached citation slot path")
            candidates.append((tuple(path), citation_handle(entry["ordinal"])))
    slots = []
    for path, expected in candidates:
        handle = _at(payload, path)
        if handle is _MISSING or expected is not None and handle != expected:
            continue  # Missing/truncated/replaced values never gain another source's identity.
        citation_handle_ordinal(handle)
        slots.append((prefix + path, handle))
    return slots


def search_source_kind(tool_name: str | None, result: Any) -> SourceKind | None:
    """The producer layout of a natural search result, or ``None`` when ``result`` is not one."""
    if not isinstance(result, Mapping):
        return None
    if tool_name == "get_url_context" and result.get("type") == "url_context_result":
        return "get_url_context"
    if tool_name == "retrieval":
        return "retrieval"
    if tool_name == "search_web" and result.get("type") == "search_web_result":
        return "search_web"
    return None


def without_source_handles(tool_name: str | None, result: Any) -> Any:
    """A stored search result without its conversation-local handles; each source keeps its canonical citation.

    A handle names a source only inside the conversation that allocated it, so copies read elsewhere omit it.
    """
    source_kind = search_source_kind(tool_name, result)
    if source_kind is None:
        return result
    slots = citation_source_slots(result, source_kind=source_kind, slot_layout="natural")
    if not slots:
        return result
    copied = deepcopy(result)
    for path, _handle in slots:
        del _at(copied, path[:-1])[path[-1]]
    return copied


def expand_source_slots(
    value: Any,
    *,
    source_kind: SourceKind,
    slot_layout: Literal["natural", "model"],
    expected_slots: list[dict[str, Any]],
    expand: Callable[[str], str],
) -> Any:
    copied = deepcopy(value)
    for path, handle in citation_source_slots(
        value, source_kind=source_kind, slot_layout=slot_layout, expected_slots=expected_slots
    ):
        parent = _at(copied, path[:-1])
        parent[path[-1]] = expand(handle)
    return copied


def _located_path(source: Any, locator: Mapping[str, Any]) -> SourcePath | None:
    if "path" in locator:
        return tuple(parse_result_path(locator["path"]))
    path: SourcePath = ()
    value = source
    for index in locator["path_indices"]:
        if index == "key":
            return None  # An object's key name is not its citation value.
        token = sorted(value)[index] if isinstance(value, dict) else index
        path += (token,)
        value = value[token]
    return path


def cached_page_citation_slots(source: Any, hint: Mapping[str, Any], page: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Translate existing authorized slots through the actual paging cursor.

    This does not search a page for cite-looking data: every output path has a
    specific canonical source path whose exact complete value must be present.
    """
    prefix = _located_path(source, page)
    if prefix is None:
        return []
    slots: list[dict[str, Any]] = []
    for source_path, handle in citation_source_slots(
        source, source_kind=hint["source_kind"], slot_layout=hint["slot_layout"], expected_slots=hint["slots"]
    ):
        if source_path[: len(prefix)] != prefix:
            continue
        relative = source_path[len(prefix) :]
        candidates: list[SourcePath] = []
        if "query" in page:
            for position, match in enumerate(page["matches"]):
                if page["kind"] == "list" and relative and relative[0] == match["index"]:
                    candidates.append(("matches", position, "preview", *relative[1:]))
                elif page["kind"] == "text" and not relative:
                    candidates.append(("matches", position, "snippet"))
        elif page["kind"] == "object":
            candidates.append(("value", *relative))
        elif page["kind"] == "list" and relative and type(relative[0]) is int:
            index = relative[0] - page["offset"]
            if index >= 0:
                candidates.append(("items", index, *relative[1:]))
        elif page["kind"] == "text" and not relative:
            candidates.append(("text",))
        for candidate in candidates:
            if _at(page, candidate) == handle:
                slots.append({"path": list(candidate), "ordinal": citation_handle_ordinal(handle)})
    return slots
