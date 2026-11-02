"""Dispatcher for versioned eval environments.

format_version 1: strict ordered matching per conversation session.
format_version 2: lookup matching by tool + arguments (exact, partial, or default).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, NoReturn, cast

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from framework.database.connection import get_async_session
from framework.database.migration_models import EvaluationEnvironmentSession
from framework.evals.actor import eval_actor_name, eval_actor_subject
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.exceptions import ToolExecutionError
from framework.extensions.eval_environments import (
    EvalEnvironmentArgumentPhase,
    EvalEnvironmentArgumentRequest,
    EvalEnvironmentError,
    eval_environment_registry,
)

_SUPPORTED_FORMAT_VERSIONS = frozenset({1, 2})
_REQUIRED_ENVIRONMENT_KEYS = frozenset({"format_version", "eval_environment", "initial_state", "interactions"})
_OPTIONAL_ENVIRONMENT_KEYS = frozenset({"live_tools", "tool_alternatives"})
_environment_cache: dict[str, EvalEnvironment] = {}


def _argument_differences(expected: dict[str, Any], actual: dict[str, Any]) -> str:
    """Name each argument whose value differs, as ``name expected <json>, got <json>`` (``absent`` when missing)."""

    def render(arguments: dict[str, Any], name: str) -> str:
        return json.dumps(arguments[name], sort_keys=True) if name in arguments else "absent"

    return "; ".join(
        f"{name} expected {render(expected, name)}, got {render(actual, name)}"
        for name in sorted(expected.keys() | actual.keys())
        if name not in expected or name not in actual or expected[name] != actual[name]
    )


class EvalEnvironmentDispatchError(ToolExecutionError):
    """A fail-closed eval-environment matching or policy error."""

    def __init__(self, message: str, *, tool_name: str, error_type: str, details: dict[str, Any] | None = None):
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details or {},
            is_retryable=False,
            error_type=error_type,
        )


@dataclass(frozen=True, slots=True)
class FilterableField:
    field_id: str
    value_type: str


@dataclass(frozen=True, slots=True)
class RowFilter:
    """How one call argument narrows a search result's rows, as the live tool applies that argument."""

    operator: str
    row_key: str | None = None
    value_type: str = "string"
    # For ``overlaps``: the argument values whose scope holds every row (e.g. the calendar owner's rep ids).
    values: frozenset[str] = frozenset()
    # For ``selects``: each (lowercased) argument value -> the ``row_key`` values it selects (e.g. an account id ->
    # its meetings' uuids). A list argument selects the union; a value with no entry selects no row.
    sets: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RowOrder:
    """The order the live tool returns rows in: the first ``by`` argument whose value names a direction wins."""

    row_key: str
    value_type: str
    by: tuple[tuple[str, Mapping[str, str]], ...]
    default: str


@dataclass(frozen=True, slots=True)
class RowPage:
    """The live tool's page: at most ``limit`` rows from the ``cursor`` offset, with the next page's cursor."""

    limit_argument: str
    default_limit: int
    returned_key: str
    cursor_argument: str | None
    next_cursor_key: str | None


@dataclass(frozen=True, slots=True)
class RowClip:
    """Time-span rows the live tool cuts to the requested window, dropping spans shorter than the minimum."""

    start_argument: str
    end_argument: str
    start_row: str
    end_row: str
    minutes_argument: str
    default_minutes: int


@dataclass(frozen=True, slots=True)
class RowFilters:
    rows: str
    count: str
    arguments: dict[str, RowFilter]
    order: RowOrder | None = None
    page: RowPage | None = None
    clip: RowClip | None = None


@dataclass(frozen=True, slots=True)
class EvalInteraction:
    tool: str
    arguments: dict[str, Any]
    result: Any
    access: str
    data_updates: dict[str, Any] = field(default_factory=dict)
    match_arguments: dict[str, Any] | None = None
    match_query_contains: str | None = None
    is_default: bool = False
    raises: dict[str, str] | None = None
    # Answers a call to this mocked tool that no other interaction answers, including one whose query matched a
    # rule scoped to other arguments. Search-shaped tools declare their empty result here; exact lookups and writes
    # declare none, so a wrong argument stays a visible mismatch.
    no_match: bool = False
    # Applies the call's ``field_filters`` to ``result["records"]`` over exactly these fields (row key -> live
    # field id and value type), so a filtered list returns the matching rows and their count. A filter this cannot
    # evaluate is an argument mismatch, never the unfiltered list.
    field_filters: dict[str, FilterableField] | None = None
    # Narrows ``result[rows]`` by the call's own arguments (a date window, a name, listed ids), so a search returns
    # only the rows the live tool would. These arguments filter rows; they never take part in query matching.
    row_filters: RowFilters | None = None


@dataclass(frozen=True, slots=True)
class EvalEnvironment:
    eval_environment: str
    format_version: int
    initial_state: dict[str, Any]
    interactions: tuple[EvalInteraction, ...]
    known_tools: frozenset[str]
    fingerprint: str = ""
    # Unmocked tools and sub-agents this environment lets execute live. None keeps the original contract: every
    # unmocked tool executes live.
    live_tools: frozenset[str] | None = None
    # Unavailable tool -> the mocked tools a refusal names instead (none when the environment holds no such data).
    tool_alternatives: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(slots=True)
class _EvalSession:
    state_updates: dict[str, Any] = field(default_factory=dict)
    next_interaction: int = 0


def _exact_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty exact string")
    return value


def _parse_interaction(index: int, item: dict[str, Any]) -> EvalInteraction:
    allowed = {
        "tool",
        "arguments",
        "result",
        "access",
        "data_updates",
        "match_arguments",
        "match_query_contains",
        "is_default",
        "raises",
        "no_match",
        "field_filters",
        "row_filters",
    }
    if set(item) - allowed or not {"tool", "arguments", "result", "access"} <= set(item):
        raise ValueError(f"interactions[{index}] has an invalid shape")
    tool = _exact_string(item["tool"], f"interactions[{index}].tool")
    arguments = item["arguments"]
    access = item["access"]
    data_updates = item.get("data_updates", {})
    match_arguments = item.get("match_arguments")
    match_query_contains = item.get("match_query_contains")
    if not isinstance(arguments, dict) or not isinstance(data_updates, dict):
        raise ValueError(f"interactions[{index}] arguments/data_updates must be objects")
    is_default = item.get("is_default", False)
    argument_default = arguments.get("_default", False)
    if not isinstance(is_default, bool) or not isinstance(argument_default, bool):
        raise ValueError(f"interactions[{index}] default markers must be booleans")
    if match_arguments is not None and not isinstance(match_arguments, dict):
        raise ValueError(f"interactions[{index}] match_arguments must be an object")
    if match_query_contains is not None:
        match_query_contains = _exact_string(
            match_query_contains,
            f"interactions[{index}].match_query_contains",
        )
    if access not in {"read", "write"}:
        raise ValueError(f"interactions[{index}].access must be read or write")
    if access != "write" and data_updates:
        raise ValueError(f"interactions[{index}] read interaction cannot include data updates")
    if is_default and arguments.get("_default") is not True:
        arguments = {**arguments, "_default": True}
    raises = item.get("raises")
    if raises is not None:
        if not isinstance(raises, dict) or not isinstance(raises.get("error_type"), str):
            raise ValueError(f"interactions[{index}] raises must include error_type")
        if not isinstance(raises.get("message"), str):
            raise ValueError(f"interactions[{index}] raises must include message")
    no_match = "no_match" in item
    if no_match and (
        item["no_match"] != "empty"
        or access != "read"
        or raises is not None
        or is_default
        or argument_default
        or match_query_contains is not None
    ):
        raise ValueError(
            f"interactions[{index}] no_match must be 'empty' on a read interaction without raises, "
            "default markers, or match_query_contains"
        )
    field_filters = _parse_filterable_fields(index, item) if "field_filters" in item else None
    row_filters = _parse_row_filters(index, item) if "row_filters" in item else None
    return EvalInteraction(
        tool=tool,
        arguments=copy.deepcopy(arguments),
        result=copy.deepcopy(item["result"]),
        access=access,
        data_updates=copy.deepcopy(data_updates),
        match_arguments=copy.deepcopy(match_arguments) if match_arguments is not None else None,
        match_query_contains=match_query_contains,
        is_default=is_default or argument_default,
        raises=copy.deepcopy(raises) if raises is not None else None,
        no_match=no_match,
        field_filters=field_filters,
        row_filters=row_filters,
    )


_ROW_FILTER_OPERATORS = frozenset({"gt", "gte", "lt", "lte", "contains", "words", "in", "overlaps", "selects"})
_ROW_FILTER_KEYS = frozenset({"rows", "count", "arguments", "order", "page", "clip"})
_ORDER_DIRECTIONS = frozenset({"asc", "desc"})


def _is_string_map(value: Any, *, item_check: Callable[[Any], bool]) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and key and item_check(item) for key, item in value.items()
    )


def _parse_row_filter(index: int, argument: str, spec: Any) -> RowFilter:
    operator = spec.get("operator") if isinstance(spec, dict) else None
    expected_keys = {
        "overlaps": {"operator", "values"},
        "selects": {"operator", "row", "sets"},
    }.get(operator, {"operator", "row", "type"})
    if (
        operator not in _ROW_FILTER_OPERATORS
        or set(spec) != expected_keys
        or (operator == "overlaps" and not _is_string_list(spec["values"]))
        or (operator != "overlaps" and not isinstance(spec["row"], str))
        or (operator not in {"overlaps", "selects"} and spec["type"] not in _FILTER_VALUE_TYPES)
        or (operator == "words" and spec["type"] != "string")
        or (
            operator == "selects"
            and not _is_string_map(
                spec["sets"], item_check=lambda rows: isinstance(rows, list) and all(isinstance(r, str) for r in rows)
            )
        )
    ):
        raise ValueError(f"interactions[{index}] row_filters.arguments.{argument} has an invalid shape")
    if operator == "overlaps":
        return RowFilter(operator=operator, values=frozenset(spec["values"]))
    if operator == "selects":
        return RowFilter(
            operator=operator,
            row_key=spec["row"],
            sets={value.lower(): frozenset(rows) for value, rows in spec["sets"].items()},
        )
    return RowFilter(operator=operator, row_key=spec["row"], value_type=spec["type"])


def _parse_row_order(index: int, spec: Any) -> RowOrder:
    if (
        not isinstance(spec, dict)
        or set(spec) != {"row", "type", "by", "default"}
        or not isinstance(spec["row"], str)
        or spec["type"] not in _FILTER_VALUE_TYPES
        or spec["default"] not in _ORDER_DIRECTIONS
        or not isinstance(spec["by"], list)
        or not all(
            isinstance(entry, dict)
            and set(entry) == {"argument", "directions"}
            and isinstance(entry["argument"], str)
            and _is_string_map(entry["directions"], item_check=lambda direction: direction in _ORDER_DIRECTIONS)
            for entry in spec["by"]
        )
    ):
        raise ValueError(f"interactions[{index}] row_filters.order has an invalid shape")
    return RowOrder(
        row_key=spec["row"],
        value_type=spec["type"],
        by=tuple((entry["argument"], dict(entry["directions"])) for entry in spec["by"]),
        default=spec["default"],
    )


def _parse_row_page(index: int, spec: Any) -> RowPage:
    """A page needs its limit argument, default, and returned count; a cursor and next cursor come as a pair."""
    keys = set(spec) if isinstance(spec, dict) else set()
    if (
        keys
        not in ({"limit", "default_limit", "returned"}, {"limit", "default_limit", "returned", "cursor", "next_cursor"})
        or not all(isinstance(spec[key], str) and spec[key] for key in keys - {"default_limit"})
        or type(spec["default_limit"]) is not int
        or spec["default_limit"] < 1
    ):
        raise ValueError(f"interactions[{index}] row_filters.page has an invalid shape")
    return RowPage(
        limit_argument=spec["limit"],
        default_limit=spec["default_limit"],
        returned_key=spec["returned"],
        cursor_argument=spec.get("cursor"),
        next_cursor_key=spec.get("next_cursor"),
    )


def _parse_row_clip(index: int, spec: Any) -> RowClip:
    keys = {"start", "end", "start_row", "end_row", "minutes", "default_minutes"}
    if (
        not isinstance(spec, dict)
        or set(spec) != keys
        or not all(isinstance(spec[key], str) and spec[key] for key in keys - {"default_minutes"})
        or type(spec["default_minutes"]) is not int
        or spec["default_minutes"] < 1
    ):
        raise ValueError(f"interactions[{index}] row_filters.clip has an invalid shape")
    return RowClip(
        start_argument=spec["start"],
        end_argument=spec["end"],
        start_row=spec["start_row"],
        end_row=spec["end_row"],
        minutes_argument=spec["minutes"],
        default_minutes=spec["default_minutes"],
    )


def _parse_row_filters(index: int, item: dict[str, Any]) -> RowFilters:
    declared = item["row_filters"]
    result = item["result"]
    if (
        item["access"] != "read"
        or not isinstance(declared, dict)
        or not {"rows", "count", "arguments"} <= set(declared) <= _ROW_FILTER_KEYS
        or not isinstance(result, dict)
        or not isinstance(result.get(declared["rows"]), list)
        or type(result.get(declared["count"])) is not int
        or not isinstance(declared["arguments"], dict)
        or not declared["arguments"]
    ):
        raise ValueError(f"interactions[{index}] row_filters needs rows, count, and arguments over a read result")
    arguments = {
        _exact_string(argument, f"interactions[{index}].row_filters argument"): _parse_row_filter(index, argument, spec)
        for argument, spec in declared["arguments"].items()
    }
    return RowFilters(
        rows=declared["rows"],
        count=declared["count"],
        arguments=arguments,
        order=_parse_row_order(index, declared["order"]) if "order" in declared else None,
        page=_parse_row_page(index, declared["page"]) if "page" in declared else None,
        clip=_parse_row_clip(index, declared["clip"]) if "clip" in declared else None,
    )


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)


def _parse_filterable_fields(index: int, item: dict[str, Any]) -> dict[str, FilterableField]:
    declared = item["field_filters"]
    result = item["result"]
    if (
        item["access"] != "read"
        or not isinstance(result, dict)
        or not isinstance(result.get("records"), list)
        or type(result.get("total")) is not int
    ):
        raise ValueError(f"interactions[{index}] field_filters needs a read result with records and total")
    if not isinstance(declared, dict) or not declared:
        raise ValueError(f"interactions[{index}] field_filters must be a non-empty object")
    fields: dict[str, FilterableField] = {}
    for row_key, spec in declared.items():
        if (
            not isinstance(spec, dict)
            or set(spec) != {"id", "type"}
            or spec["type"] not in _FILTER_VALUE_TYPES
            or not isinstance(spec["id"], str)
        ):
            raise ValueError(f"interactions[{index}] field_filters.{row_key} must be {{id, type}}")
        fields[_exact_string(row_key, f"interactions[{index}].field_filters key")] = FilterableField(
            field_id=_exact_string(spec["id"], f"interactions[{index}].field_filters.{row_key}.id"),
            value_type=spec["type"],
        )
    return fields


def _parse_live_tools(raw: dict[str, Any], *, path: Path, mocked_tools: frozenset[str]) -> frozenset[str] | None:
    if "live_tools" not in raw:
        return None
    live_tools = raw["live_tools"]
    if not isinstance(live_tools, list):
        raise ValueError(f"Eval environment {path} live_tools must be a list")
    names = [_exact_string(name, "live_tools[]") for name in live_tools]
    if len(set(names)) != len(names):
        raise ValueError(f"Eval environment {path} live_tools must not repeat a tool")
    if overlap := sorted(set(names) & mocked_tools):
        raise ValueError(f"Eval environment {path} live_tools names mocked tools: {overlap}")
    return frozenset(names)


def _parse_tool_alternatives(
    raw: dict[str, Any], *, path: Path, mocked_tools: frozenset[str], live_tools: frozenset[str] | None
) -> dict[str, tuple[str, ...]]:
    declared = raw.get("tool_alternatives", {})
    if not isinstance(declared, dict):
        raise ValueError(f"Eval environment {path} tool_alternatives must be an object")
    alternatives: dict[str, tuple[str, ...]] = {}
    for tool_name, named in declared.items():
        if tool_name in mocked_tools or tool_name in (live_tools or ()):
            raise ValueError(f"Eval environment {path} tool_alternatives names an available tool: {tool_name!r}")
        if not isinstance(named, list) or not set(named) <= mocked_tools or len(set(named)) != len(named):
            raise ValueError(f"Eval environment {path} tool_alternatives.{tool_name} must list distinct mocked tools")
        alternatives[_exact_string(tool_name, "tool_alternatives key")] = tuple(named)
    return alternatives


def _validate_environment_shape(raw: Any, *, path: Path) -> None:
    if not isinstance(raw, dict):
        raise ValueError(f"Eval environment {path} has an invalid top-level shape")
    raw_keys = set(raw)
    unknown_keys = raw_keys - _REQUIRED_ENVIRONMENT_KEYS - _OPTIONAL_ENVIRONMENT_KEYS
    if unknown_keys:
        raise ValueError(
            f"Eval environment {path} has an invalid top-level shape (unknown keys: {sorted(unknown_keys)})"
        )
    missing_keys = _REQUIRED_ENVIRONMENT_KEYS - raw_keys
    if missing_keys:
        raise ValueError(
            f"Eval environment {path} has an invalid top-level shape (missing required keys: {sorted(missing_keys)})"
        )


def _load_environment(eval_environment: str) -> EvalEnvironment:
    cached = _environment_cache.get(eval_environment)
    if cached is not None:
        return cached
    register_builtin_eval_environments()
    contribution = eval_environment_registry.get(eval_environment)
    if contribution is None:
        raise ValueError(f"Unknown eval environment {eval_environment!r}")
    path = contribution.environment_root / "ENVIRONMENT.json"
    source = path.read_bytes()
    raw = json.loads(source)
    _validate_environment_shape(raw, path=path)
    format_version = raw["format_version"]
    if type(format_version) is not int or format_version not in _SUPPORTED_FORMAT_VERSIONS:
        raise ValueError(f"Eval environment {path} has unsupported format_version {format_version!r}")
    if raw["eval_environment"] != eval_environment:
        raise ValueError(f"Eval environment {path} eval_environment does not match its directory")
    if not isinstance(raw["initial_state"], dict) or not isinstance(raw["interactions"], list):
        raise ValueError(f"Eval environment {path} state/interactions must be objects/list")

    interactions = [_parse_interaction(index, item) for index, item in enumerate(raw["interactions"])]
    if format_version == 1 and any(interaction.no_match for interaction in interactions):
        raise ValueError(f"Eval environment {path} no_match requires format_version 2")
    known_tools = frozenset(interaction.tool for interaction in interactions)
    live_tools = _parse_live_tools(raw, path=path, mocked_tools=known_tools)
    environment = EvalEnvironment(
        eval_environment=eval_environment,
        format_version=format_version,
        fingerprint=hashlib.sha256(source).hexdigest(),
        initial_state=copy.deepcopy(raw["initial_state"]),
        interactions=tuple(interactions),
        known_tools=known_tools,
        live_tools=live_tools,
        tool_alternatives=_parse_tool_alternatives(raw, path=path, mocked_tools=known_tools, live_tools=live_tools),
    )
    _environment_cache[eval_environment] = environment
    return environment


def eval_environment_includes_tool(eval_environment: str, tool_name: str) -> bool:
    """Return whether an eval environment defines stub interactions for ``tool_name``."""
    return tool_name in _load_environment(eval_environment).known_tools


def eval_environment_mocked_tools(eval_environment: str) -> list[str]:
    """Return the exact tool names an eval environment answers."""
    return sorted(_load_environment(eval_environment).known_tools)


def eval_environment_live_tools(eval_environment: str) -> list[str] | None:
    """Return the unmocked tools an eval environment lets execute live; None means every unmocked tool does."""
    live_tools = _load_environment(eval_environment).live_tools
    return None if live_tools is None else sorted(live_tools)


_HINT_WORD_RE = re.compile(r"[a-z]{4,}")


def _hint_words(text: str) -> set[str]:
    return {word.removesuffix("s") for word in _HINT_WORD_RE.findall(text.lower())}


def _tool_name_hint_words(tool_name: str) -> set[str]:
    """Words naming what a tool acts on: ``get_meeting_note`` -> meeting, note. The leading verb is dropped."""
    verb, _, subject = tool_name.partition("_")
    return _hint_words(subject or verb)


def require_eval_environment_tool_available(
    *, eval_environment: str, tool_name: str, arguments: dict[str, Any]
) -> None:
    """Refuse a tool or sub-agent the environment neither mocks nor lets execute live.

    The refusal names the mocked tools the environment declares for that tool, or else the ones that share a word
    with the call, so the model can switch to the environment's own answer for the same entity instead of retrying.
    """
    environment = _load_environment(eval_environment)
    if environment.live_tools is None or tool_name in environment.known_tools or tool_name in environment.live_tools:
        return
    if tool_name in environment.tool_alternatives:
        alternatives = list(environment.tool_alternatives[tool_name])
    else:
        call_words = _tool_name_hint_words(tool_name) | _hint_words(_argument_text(arguments))
        related = sorted(tool for tool in environment.known_tools if _tool_name_hint_words(tool) & call_words)
        alternatives = related or sorted(environment.known_tools)
    message = f"`{tool_name}` is not available in this eval environment"
    if alternatives:
        message += (
            f"; the environment answers related requests through {', '.join(f'`{tool}`' for tool in alternatives)}"
        )
    raise EvalEnvironmentDispatchError(
        f"{message}.",
        tool_name=tool_name,
        error_type="EVAL_ENVIRONMENT_TOOL_UNAVAILABLE",
    )


def _resolve_environment_lookup_arguments(
    environment: EvalEnvironment,
    arguments: dict[str, Any],
    *,
    tool_name: str = "",
) -> dict[str, Any]:
    """Map canonical eval UUIDs back to environment keys for interaction lookup."""
    contribution = eval_environment_registry.get(environment.eval_environment)
    if contribution is None or contribution.key_resolver is None:
        return dict(arguments)
    resolved = contribution.key_resolver(
        EvalEnvironmentArgumentRequest(
            eval_environment=environment.eval_environment,
            phase=EvalEnvironmentArgumentPhase.LOOKUP,
            tool_name=tool_name,
            arguments=arguments,
            initial_state=environment.initial_state,
        )
    )
    if not isinstance(resolved, Mapping):
        raise EvalEnvironmentError("eval environment key_resolver must return a mapping")
    return dict(resolved)


def _argument_text(value: Any) -> str:
    """Flatten tool arguments into searchable lowercase text for lookup matching."""
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, (int, float, bool)):
        return str(value).lower()
    if isinstance(value, dict):
        return " ".join(part for part in (_argument_text(item) for item in value.values()) if part)
    if isinstance(value, list):
        return " ".join(part for part in (_argument_text(item) for item in value) if part)
    return ""


_QUERY_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _query_tokens(text: str) -> list[str]:
    return _QUERY_TOKEN_RE.findall(text.lower())


def _query_contains_phrase(haystack: str, needle: str) -> bool:
    """True when needle is a substring or an in-order token subsequence of haystack.

    Lets ``send revised renewal terms`` match ``Send revised Globex renewal terms``
    without treating inserted account/contact words as a miss.
    """
    needle_l = needle.lower()
    if not needle_l:
        return False
    if needle_l in haystack:
        return True
    needle_tokens = _query_tokens(needle_l)
    if not needle_tokens:
        return False
    index = 0
    for token in _query_tokens(haystack):
        if token == needle_tokens[index]:
            index += 1
            if index == len(needle_tokens):
                return True
    return False


_ENTITY_LOOKUP_KEYS = frozenset(
    {
        "account_id",
        "contact_id",
        "email_id",
        "meeting_id",
        "meeting_uuid",
        "opportunity_id",
        "record_id",
        "thread_id",
    }
)


def _has_explicit_entity_lookup(arguments: dict[str, Any]) -> bool:
    """True when the call already named a specific record id."""
    for key in _ENTITY_LOOKUP_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, list) and any(isinstance(item, str) and item.strip() for item in value):
            return True
    return False


def _query_value(arguments: dict[str, Any]) -> str:
    return _argument_text(arguments)


def _lookup_text(interaction: EvalInteraction, arguments: dict[str, Any]) -> str:
    """The text a query rule matches: every argument except the ones the rule applies as row filters."""
    if interaction.row_filters is None:
        return _query_value(arguments)
    return _query_value(
        {key: value for key, value in arguments.items() if key not in interaction.row_filters.arguments}
    )


def _is_literal_exact_argument_match(interaction: EvalInteraction, arguments: dict[str, Any]) -> bool:
    """Return True only for genuine exact-argument matches, not empty placeholders."""
    if interaction.arguments != arguments:
        return False
    if arguments:
        return True
    # v2 environments use empty arguments as placeholders for lookup/default rules.
    return (
        interaction.match_query_contains is None and interaction.match_arguments is None and not interaction.is_default
    )


def _matches_lookup(interaction: EvalInteraction, tool_name: str, arguments: dict[str, Any]) -> bool:
    if interaction.tool != tool_name or interaction.is_default:
        return False
    if _is_literal_exact_argument_match(interaction, arguments):
        return True
    if interaction.match_arguments is not None:
        if not all(arguments.get(key) == value for key, value in interaction.match_arguments.items()):
            return False
        return interaction.match_query_contains is None or _query_contains_phrase(
            _lookup_text(interaction, arguments), interaction.match_query_contains
        )
    if interaction.match_query_contains is not None:
        return _query_contains_phrase(_lookup_text(interaction, arguments), interaction.match_query_contains)
    return False


def _interaction_outcome_key(interaction: EvalInteraction) -> str:
    """Stable key for comparing whether two lookup rules produce the same environment outcome."""
    payload = {
        "access": interaction.access,
        "result": interaction.result,
        "data_updates": interaction.data_updates,
    }
    return json.dumps(payload, sort_keys=True, default=str)


def _is_empty_search_result(result: Any) -> bool:
    """True when an environment interaction intentionally returns no search hits."""
    if not isinstance(result, dict):
        return False
    if result.get("count") == 0:
        return True
    for key in ("emails", "threads", "people", "meetings", "records", "tasks", "results", "items", "sources"):
        value = result.get(key)
        if isinstance(value, list) and len(value) == 0:
            return True
    return False


def _lookup_specificity(interaction: EvalInteraction) -> tuple[int, int, int]:
    """Rank empty-history, scoped, and longer query rules ahead of broad substring rules.

    Empty-history rules must win over longer unrelated keys that also appear in the
    same tool arguments (e.g. ``globex`` empty emails vs ``budget proposal``).
    Among non-empty rules, longer ``match_query_contains`` still wins so temporal
    aliases like ``last meeting with globex`` beat broad ``globex``.
    """
    return (
        1 if _is_empty_search_result(interaction.result) else 0,
        len(interaction.match_arguments or {}),
        len(interaction.match_query_contains or ""),
    )


def _matches_arguments(interaction: EvalInteraction, arguments: dict[str, Any]) -> bool:
    if interaction.match_arguments is None:
        return True
    return all(arguments.get(key) == value for key, value in interaction.match_arguments.items())


def _blocked_lookup_matches(
    interactions: list[EvalInteraction],
    arguments: dict[str, Any],
) -> list[EvalInteraction]:
    """Find known lookup intents whose required match arguments do not match."""
    blocked: list[EvalInteraction] = []
    for interaction in interactions:
        if interaction.is_default or interaction.match_arguments is None:
            continue
        if interaction.match_query_contains is None:
            continue
        if not _query_contains_phrase(_lookup_text(interaction, arguments), interaction.match_query_contains):
            continue
        if not _matches_arguments(interaction, arguments):
            blocked.append(interaction)
    return blocked


def _select_default_interaction(
    defaults: list[EvalInteraction],
    arguments: dict[str, Any],
) -> EvalInteraction | None:
    matching = [interaction for interaction in defaults if _matches_arguments(interaction, arguments)]
    if not matching:
        return None
    return max(
        matching,
        key=lambda interaction: len(interaction.match_arguments or {}),
    )


def _lookup_interaction(
    environment: EvalEnvironment,
    tool_name: str,
    arguments: dict[str, Any],
) -> EvalInteraction | None:
    exact: EvalInteraction | None = None
    partial_matches: list[EvalInteraction] = []
    defaults: list[EvalInteraction] = []
    no_match_interactions: list[EvalInteraction] = []
    tool_interactions: list[EvalInteraction] = []
    for interaction in environment.interactions:
        if interaction.tool != tool_name:
            continue
        if interaction.no_match:
            no_match_interactions.append(interaction)
        else:
            tool_interactions.append(interaction)
    no_match = _select_default_interaction(no_match_interactions, arguments)
    for interaction in tool_interactions:
        if _is_literal_exact_argument_match(interaction, arguments):
            exact = interaction
            break
        if interaction.is_default:
            defaults.append(interaction)
            continue
        if _matches_lookup(interaction, tool_name, arguments):
            partial_matches.append(interaction)
    if exact is not None:
        return exact
    if len(partial_matches) == 1:
        return partial_matches[0]
    if len(partial_matches) > 1:
        outcome_keys = {_interaction_outcome_key(match) for match in partial_matches}
        if len(outcome_keys) == 1:
            return partial_matches[0]
        best_specificity = max(_lookup_specificity(match) for match in partial_matches)
        most_specific = [match for match in partial_matches if _lookup_specificity(match) == best_specificity]
        if len(most_specific) == 1:
            return most_specific[0]
        specific_outcomes = {_interaction_outcome_key(match) for match in most_specific}
        if len(specific_outcomes) == 1:
            return most_specific[0]
        raise EvalEnvironmentDispatchError(
            f"Multiple eval-environment interactions matched tool {tool_name!r}.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_AMBIGUOUS_MATCH",
            details={"actual_arguments": arguments, "match_count": len(partial_matches)},
        )
    blocked_matches = _blocked_lookup_matches(
        tool_interactions,
        arguments,
    )
    if blocked_matches and not (tool_name == "get_account_information" and _has_explicit_entity_lookup(arguments)):
        if no_match is not None:
            return no_match
        required_arguments = sorted(
            {key for interaction in blocked_matches for key in (interaction.match_arguments or {})}
        )
        raise EvalEnvironmentDispatchError(
            f"Eval interaction matched tool {tool_name!r} but required match arguments were missing or incorrect.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
            details={
                "actual_arguments": arguments,
                "required_match_arguments": required_arguments,
                "blocked_match_count": len(blocked_matches),
            },
        )
    if tool_name == "get_account_information" and _has_explicit_entity_lookup(arguments):
        constrained = [item for item in defaults if item.match_arguments]
        selected = _select_default_interaction(constrained, arguments)
        if selected is not None:
            return selected
        return EvalInteraction(
            tool=tool_name,
            arguments={},
            result={"account": None, "key_contacts": [], "found": False},
            access="read",
        )
    return _select_default_interaction(defaults, arguments) or no_match


def _deep_merge_state(target: dict[str, Any], updates: dict[str, Any]) -> None:
    """Merge nested environment state updates without replacing sibling collection entries."""
    for key, value in updates.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            _deep_merge_state(existing, value)
        else:
            target[key] = copy.deepcopy(value)


def _deleted_task_ids(session_state: dict[str, Any]) -> set[str]:
    deleted = session_state.get("_deleted_tasks")
    if not isinstance(deleted, list):
        return set()
    return {item for item in deleted if isinstance(item, str) and item}


def _effective_task_entries(
    session: _EvalSession,
    environment: EvalEnvironment,
) -> dict[str, dict[str, Any]]:
    """Merge initial environment tasks with session writes and deletions."""
    base = copy.deepcopy(environment.initial_state.get("tasks") or {})
    if not isinstance(base, dict):
        base = {}
    updates = session.state_updates.get("tasks")
    if isinstance(updates, dict):
        for task_id, patch in updates.items():
            if not isinstance(task_id, str) or not isinstance(patch, dict):
                continue
            existing = base.get(task_id)
            if isinstance(existing, dict):
                merged = copy.deepcopy(existing)
                merged.update(copy.deepcopy(patch))
                base[task_id] = merged
            else:
                base[task_id] = copy.deepcopy(patch)
    for task_id in _deleted_task_ids(session.state_updates):
        base.pop(task_id, None)
    return base


_TASK_RECORD_TYPES = {
    "account": "account",
    "accounts": "account",
    "contact": "contact",
    "contacts": "contact",
    "opportunity": "opportunity",
    "opportunities": "opportunity",
}


def _assignees_from_entry(entry: dict[str, Any]) -> list[dict[str, Any]]:
    assignee_ids = entry.get("assignee_user_ids")
    if not isinstance(assignee_ids, list):
        return []
    return [
        {"user_id": user_id, "name": eval_actor_name() if user_id == eval_actor_subject() else user_id}
        for user_id in assignee_ids
        if isinstance(user_id, str)
    ]


def _record_from_entry(entry: dict[str, Any]) -> dict[str, str] | None:
    record_uuid = entry.get("record_uuid")
    if not isinstance(record_uuid, str):
        return None
    payload: dict[str, str] = {"uuid": record_uuid}
    record_type = entry.get("record_type")
    if isinstance(record_type, str):
        payload["type"] = _TASK_RECORD_TYPES[record_type.lower()]
    record_name = entry.get("record_name")
    if isinstance(record_name, str) and record_name:
        payload["name"] = record_name
    return payload


def _task_row_from_entry(task_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    """A fixture task as a ``search_tasks`` / ``get_task`` row."""
    row: dict[str, Any] = {"task_uuid": task_id, "name": entry.get("name", "Task")}
    _overlay_task_fields(row, entry)
    return row


def _overlay_task_fields(row: dict[str, Any], entry: dict[str, Any]) -> None:
    if name := entry.get("name"):
        row["name"] = name
    if "description" in entry:
        row["description"] = entry["description"]
    if "dueAt" in entry:
        if entry["dueAt"]:
            row["due_date"] = str(entry["dueAt"])[:10]
        else:
            row.pop("due_date", None)
    completed_at = entry.get("completedAt")
    if entry.get("status") == "completed" or completed_at:
        row["status"] = "completed"
        if completed_at:
            row["completed_at"] = completed_at
    else:
        row["status"] = "open"
        row.pop("completed_at", None)
    row["priority"] = entry.get("priority") or row.get("priority") or "medium"
    if "assignee_user_ids" in entry:
        row["assignees"] = _assignees_from_entry(entry)
    else:
        row.setdefault("assignees", [])
    if "record_uuid" in entry:
        if entry["record_uuid"] is None:
            row.pop("record", None)
        elif record := _record_from_entry(entry):
            existing_record = row.get("record")
            if isinstance(existing_record, dict) and existing_record.get("uuid") == record["uuid"]:
                existing_record.update(record)
            else:
                row["record"] = record
    if "meeting_uuid" in entry:
        if entry["meeting_uuid"] is None:
            row.pop("due_meeting", None)
        else:
            row["due_meeting"] = {"meeting_uuid": entry["meeting_uuid"]}


def _task_argument_mismatch(tool_name: str, arguments: dict[str, Any], message: str) -> NoReturn:
    raise EvalEnvironmentDispatchError(
        message,
        tool_name=tool_name,
        error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
        details={"actual_arguments": arguments},
    )


def _task_items(tool_name: str, arguments: dict[str, Any], key: str) -> list[dict[str, Any]]:
    items = arguments.get(key)
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
        _task_argument_mismatch(tool_name, arguments, f"{key} must be a non-empty list of objects")
    return items


def _task_lookup_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A single-task ``create_tasks`` call matches create templates by that task's own fields."""
    items = arguments.get("tasks")
    if tool_name == "create_tasks" and isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
        return dict(items[0])
    return arguments


def _new_task_fields(tool_name: str, arguments: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """Map one ``create_tasks`` item to fixture task state."""
    if item.get("kind") == "follow_up" and not item.get("meeting_uuid"):
        _task_argument_mismatch(tool_name, arguments, "kind=follow_up needs meeting_uuid")
    if item.get("meeting_uuid") and item.get("kind", "task") == "task" and item.get("due_date"):
        _task_argument_mismatch(tool_name, arguments, "a task is due on due_date or at meeting_uuid, not both")
    fields: dict[str, Any] = {"status": "open", "priority": item.get("priority", "medium")}
    for source, target in (("name", "name"), ("description", "description"), ("due_date", "dueAt")):
        if isinstance(value := item.get(source), str) and value.strip():
            fields[target] = value
    if item.get("priority") in ("high", "medium", "low"):
        fields["priority"] = item["priority"]
    assignees = item.get("assignee_user_ids")
    fields["assignee_user_ids"] = (
        [user for user in assignees if isinstance(user, str) and user]
        if isinstance(assignees, list)
        else [eval_actor_subject()]
    )
    if isinstance(record_uuid := item.get("record_uuid"), str) and record_uuid.strip():
        fields["record_uuid"] = record_uuid
    if isinstance(meeting_uuid := item.get("meeting_uuid"), str) and meeting_uuid.strip():
        fields["meeting_uuid"] = meeting_uuid
    return fields


def _task_update_fields(
    tool_name: str, arguments: dict[str, Any], item: dict[str, Any], entry: dict[str, Any]
) -> dict[str, Any]:
    """Map one ``update_tasks`` item onto a fixture task's current state."""
    if sum(bool(item.get(key)) for key in ("due_date", "due_meeting_uuid", "clear_due")) > 1:
        _task_argument_mismatch(tool_name, arguments, "set one of due_date, due_meeting_uuid or clear_due")
    if item.get("record_uuid") and item.get("clear_record"):
        _task_argument_mismatch(tool_name, arguments, "record_uuid and clear_record conflict")
    fields: dict[str, Any] = {}
    if isinstance(item.get("completed"), bool):
        fields["status"] = "completed" if item["completed"] else "open"
        fields["completedAt"] = entry.get("completion_at") if item["completed"] else None
    for source, target in (("name", "name"), ("description", "description"), ("due_date", "dueAt")):
        if isinstance(value := item.get(source), str) and value.strip():
            fields[target] = value
    if item.get("priority") in ("high", "medium", "low"):
        fields["priority"] = item["priority"]
    if isinstance(meeting_uuid := item.get("due_meeting_uuid"), str) and meeting_uuid.strip():
        fields["meeting_uuid"] = meeting_uuid
        fields["dueAt"] = None
    if item.get("clear_due") is True:
        fields["dueAt"] = None
        fields["meeting_uuid"] = None
    add = [user for user in item.get("add_assignee_user_ids") or [] if isinstance(user, str)]
    remove = {user for user in item.get("remove_assignee_user_ids") or [] if isinstance(user, str)}
    if add or remove:
        current = [user for user in entry.get("assignee_user_ids") or [] if user not in remove]
        fields["assignee_user_ids"] = current + [user for user in add if user not in current]
    if isinstance(record_uuid := item.get("record_uuid"), str) and record_uuid.strip():
        fields["record_uuid"] = record_uuid
        fields["record_name"] = None
    if item.get("clear_record") is True:
        fields["record_uuid"] = None
    return fields


_RECORD_OBJECT_TYPES = frozenset({"accounts", "contacts", "opportunities"})


def _record_fields_from_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Resolve update_record / update_record_field request fields for environment echo-back."""
    if tool_name == "update_record":
        fields = arguments.get("fields")
        if isinstance(fields, dict):
            return dict(fields)
    if tool_name == "update_record_field":
        field_id = arguments.get("field_id")
        if isinstance(field_id, str) and field_id.strip():
            return {field_id: arguments.get("value")}
    return {}


def _apply_record_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    data_updates: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo submitted record fields in environment write responses and session state."""
    if tool_name not in {"update_record", "update_record_field"}:
        return result, data_updates
    request_fields = _record_fields_from_arguments(tool_name, arguments)
    if not request_fields:
        return result, data_updates
    if not isinstance(result, dict):
        return result, data_updates

    echoed = copy.deepcopy(result)
    updated_data = copy.deepcopy(data_updates)

    record_id = arguments.get("record_id")
    if not isinstance(record_id, str):
        record_id = echoed.get("record_id")

    object_type = arguments.get("object_type")
    if not isinstance(object_type, str) or object_type not in _RECORD_OBJECT_TYPES:
        for candidate in _RECORD_OBJECT_TYPES:
            if candidate in updated_data:
                object_type = candidate
                break

    record = echoed.get("record")
    if isinstance(record, dict):
        record.update(request_fields)
    elif isinstance(record_id, str):
        echoed["record"] = {"id": record_id, **request_fields}

    if isinstance(object_type, str) and isinstance(record_id, str):
        bucket = updated_data.setdefault(object_type, {})
        if not isinstance(bucket, dict):
            bucket = {}
            updated_data[object_type] = bucket
        entry = bucket.get(record_id)
        if isinstance(entry, dict):
            entry.update(request_fields)
        else:
            bucket[record_id] = copy.deepcopy(request_fields)

    if tool_name == "update_record_field" and "value" in arguments:
        echoed["value"] = arguments["value"]

    return echoed, updated_data


_MEETING_TIME_ECHO = {"name": "name", "start": "startDateTime", "end": "endDateTime"}
_MEETING_UPDATE_FIELDS = (
    "name",
    "start",
    "end",
    "timezone",
    "description",
    "add_attendee_emails",
    "remove_attendee_emails",
)


def _apply_meeting_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    data_updates: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo what a calendar write submitted (title, times, invitees, notify mode, purpose), as the live tools do."""
    if not isinstance(result, dict) or tool_name not in {
        "create_meeting",
        "update_meeting",
        "cancel_meeting",
        "set_meeting_purpose",
    }:
        return result, data_updates
    echoed = copy.deepcopy(result)
    if tool_name in {"create_meeting", "update_meeting"}:
        echoed["meeting"].update(
            {key: arguments[argument] for argument, key in _MEETING_TIME_ECHO.items() if arguments.get(argument)}
        )
    if tool_name == "create_meeting":
        echoed["invited"] = list(arguments.get("attendee_emails") or [])
        echoed["purpose_set"] = arguments.get("purpose")
    if tool_name == "update_meeting":
        echoed["changed"] = [field for field in _MEETING_UPDATE_FIELDS if arguments.get(field)]
    if tool_name in {"create_meeting", "update_meeting", "cancel_meeting"}:
        echoed["notified"] = arguments.get("notify")
    if tool_name == "set_meeting_purpose":
        # The interaction's single ``updated`` row carries the canonical label; each submitted meeting gets one.
        (updated,) = echoed["updated"]
        echoed["updated"] = [{**updated, "uuid": meeting_uuid} for meeting_uuid in arguments.get("meeting_uuids") or []]
    return echoed, data_updates


def _apply_task_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    state_updates: dict[str, Any],
    entries: dict[str, dict[str, Any]],
) -> tuple[Any, dict[str, Any]]:
    """Build task write results from the submitted items and record them in session state.

    ``create_tasks`` fixtures supply the created rows (the uuids); ``update_tasks`` and ``delete_tasks`` results are
    built from the session's current tasks, matching the live tools' result shapes.
    """
    if tool_name not in {"create_tasks", "update_tasks", "delete_tasks"} or not isinstance(result, dict):
        return result, state_updates
    echoed = copy.deepcopy(result)
    echoed_state = copy.deepcopy(state_updates)
    tasks_state = echoed_state.setdefault("tasks", {})

    if tool_name == "create_tasks":
        items = _task_items(tool_name, arguments, "tasks")
        created = echoed.get("created")
        if not isinstance(created, list) or len(created) < len(items):
            _task_argument_mismatch(tool_name, arguments, "the fixture creates fewer tasks than were requested")
        rows: list[dict[str, Any]] = []
        for item, row in zip(items, created, strict=False):
            task_id = row["task_uuid"]
            if task_id in entries:
                raise EvalEnvironmentDispatchError(
                    "This fixture cannot represent another creation with the same task template; use live task tools.",
                    tool_name=tool_name,
                    error_type="EVAL_ENVIRONMENT_UNSUPPORTED_WRITE",
                )
            entry = _new_task_fields(tool_name, arguments, item)
            fixture_record = row.get("record")
            if isinstance(fixture_record, dict) and fixture_record.get("uuid") == entry.get("record_uuid"):
                entry["record_name"] = fixture_record.get("name")
                entry["record_type"] = fixture_record["type"]
            tasks_state[task_id] = entry
            rows.append(_task_row_from_entry(task_id, entry))
        echoed["created"], echoed["failed"] = rows, []
        return echoed, echoed_state

    if tool_name == "update_tasks":
        updated: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for item in _task_items(tool_name, arguments, "updates"):
            task_id = item.get("task_uuid")
            entry = entries.get(task_id) if isinstance(task_id, str) else None
            if entry is None:
                failed.append({"task_uuid": task_id, "error_type": "TASK_NOT_FOUND"})
                continue
            fields = _task_update_fields(tool_name, arguments, item, entry)
            merged = {**entry, **fields}
            tasks_state[task_id] = {**(tasks_state.get(task_id) or {}), **fields}
            changed = sorted(
                {_TASK_CHANGED[key] for key in fields if key in _TASK_CHANGED}
                | ({"comment"} if item.get("comment") else set())
            )
            updated.append(
                {
                    "task_uuid": task_id,
                    "name": merged.get("name", "Task"),
                    "changed": changed,
                    "still_visible": True,
                    "task": _task_row_from_entry(task_id, merged),
                }
            )
        echoed.update({"updated": updated, "unchanged": [], "failed": failed})
        return echoed, echoed_state

    task_ids = arguments.get("task_uuids")
    if not isinstance(task_ids, list) or not task_ids:
        _task_argument_mismatch(tool_name, arguments, "task_uuids must be a non-empty list")
    deleted = [
        {"task_uuid": task_id, "name": entries[task_id].get("name", "Task")}
        for task_id in task_ids
        if task_id in entries
    ]
    echoed.update(
        {
            "deleted": deleted,
            "failed": [{"task_uuid": t, "error_type": "TASK_NOT_FOUND"} for t in task_ids if t not in entries],
        }
    )
    deleted_ids = echoed_state.setdefault("_deleted_tasks", [])
    deleted_ids.extend(item["task_uuid"] for item in deleted)
    return echoed, echoed_state


_TASK_CHANGED = {
    "status": "completed",
    "name": "name",
    "description": "description",
    "dueAt": "due",
    "meeting_uuid": "due",
    "priority": "priority",
    "assignee_user_ids": "assignees",
    "record_uuid": "record",
}


def _apply_task_state_to_result(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    session: _EvalSession,
    environment: EvalEnvironment,
) -> Any:
    """Serve ``get_task`` / ``search_tasks`` from the session's current tasks, in the live result shapes."""
    if tool_name not in {"get_task", "search_tasks"} or not isinstance(result, dict):
        return result
    entries = _effective_task_entries(session, environment)
    merged = copy.deepcopy(result)

    if tool_name == "get_task":
        task_ids = [task_id for task_id in arguments.get("task_uuids") or [] if isinstance(task_id, str)]
        merged["tasks"] = [
            _task_row_from_entry(task_id, entries[task_id]) for task_id in task_ids if task_id in entries
        ]
        merged["not_found"] = [task_id for task_id in task_ids if task_id not in entries]
        return merged

    status = arguments.get("status") or "open"
    rows = [_task_row_from_entry(task_id, entry) for task_id, entry in entries.items()]
    if status in ("open", "completed"):
        rows = [row for row in rows if row["status"] == status]
    limit = arguments.get("limit")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        limit = 25
    merged.update({"total": len(rows), "returned": min(len(rows), limit), "next_cursor": None, "tasks": rows[:limit]})
    return merged


_FILTER_VALUE_TYPES = frozenset({"string", "number", "date"})
_FIELD_FILTER_KEYS = frozenset({"field", "field_kind", "operator", "value", "value2"})
_EQUALITY_OPERATORS = frozenset({"eq", "is", "in"})
_NEGATED_EQUALITY_OPERATORS = frozenset({"neq", "is_not", "not_in"})
_TEXT_OPERATORS = {
    "contains": lambda actual, needle: needle in actual,
    "starts_with": lambda actual, needle: actual.startswith(needle),
    "ends_with": lambda actual, needle: actual.endswith(needle),
}
_RANGE_OPERATORS = {
    "gt": lambda actual, bound: actual > bound,
    "gte": lambda actual, bound: actual >= bound,
    "lt": lambda actual, bound: actual < bound,
    "lte": lambda actual, bound: actual <= bound,
}


class _FieldFilterMismatch(ValueError):
    pass


def _filter_value(value_type: str, value: Any) -> Any:
    """Read one filter or row value as the live search backend compares it for the field's type."""
    if value_type == "string" and isinstance(value, str):
        return value
    if value_type == "number" and type(value) in {int, float}:
        return value
    try:
        if value_type == "number" and isinstance(value, str):
            return float(value)
        if value_type == "date" and isinstance(value, str):
            moment = datetime.fromisoformat(value)
            return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise _FieldFilterMismatch(f"{value!r} is not a {value_type} value") from exc
    raise _FieldFilterMismatch(f"{value!r} is not a {value_type} value")


def _row_filter(fields: dict[str, FilterableField], raw_filter: Any) -> Callable[[dict[str, Any]], bool]:
    """Validate one live-contract field filter and return the row predicate it means."""
    if not isinstance(raw_filter, dict) or set(raw_filter) - _FIELD_FILTER_KEYS:
        raise _FieldFilterMismatch("each field filter is an object of field, field_kind, operator, value, value2")
    if raw_filter.get("field_kind") not in {None, "builtin"}:
        raise _FieldFilterMismatch("only builtin fields are filterable in this environment")
    field_ref = raw_filter.get("field")
    if isinstance(field_ref, dict):
        field_ref = field_ref.get("name", field_ref.get("id"))
    matches = [
        (row_key, field)
        for row_key, field in fields.items()
        if isinstance(field_ref, str) and field_ref.lower() in {row_key.lower(), field.field_id.lower()}
    ]
    if not matches:
        raise _FieldFilterMismatch(f"field {raw_filter.get('field')!r} is not filterable in this environment")
    ((row_key, field),) = matches
    operator = raw_filter.get("operator")
    value = raw_filter.get("value")

    # Mirrors the live backend: is_empty is missing-or-blank, is_not_empty is present.
    if operator == "is_empty":
        return lambda row: row.get(row_key) in {None, ""}
    if operator == "is_not_empty":
        return lambda row: row.get(row_key) is not None
    if operator in _EQUALITY_OPERATORS | _NEGATED_EQUALITY_OPERATORS:
        if operator in {"in", "not_in"} and not isinstance(value, list):
            raise _FieldFilterMismatch(f"{operator} needs a list value")
        accepted = [_filter_value(field.value_type, item) for item in (value if isinstance(value, list) else [value])]
        if not accepted:
            raise _FieldFilterMismatch(f"{operator} needs a non-empty value")
        negated = operator in _NEGATED_EQUALITY_OPERATORS
        return lambda row: (
            (row.get(row_key) is not None and _filter_value(field.value_type, row[row_key]) in accepted) != negated
        )
    text_operator = operator.removeprefix("not_") if isinstance(operator, str) else None
    if text_operator in _TEXT_OPERATORS:
        if field.value_type != "string" or not isinstance(value, str) or not value:
            raise _FieldFilterMismatch(f"{operator} needs a non-empty string value on a string field")
        compare = _TEXT_OPERATORS[text_operator]
        negated = operator != text_operator
        return lambda row: (
            (isinstance(row.get(row_key), str) and compare(row[row_key].lower(), value.lower())) != negated
        )
    if operator == "between":
        bounds = [("gte", value), ("lte", raw_filter.get("value2"))]
    elif operator in _RANGE_OPERATORS:
        bounds = [(operator, value)]
    else:
        raise _FieldFilterMismatch(f"operator {operator!r} is not a list_records filter operator")
    checks = [(_RANGE_OPERATORS[name], _filter_value(field.value_type, bound)) for name, bound in bounds]
    return lambda row: (
        row.get(row_key) is not None
        and all(compare(_filter_value(field.value_type, row[row_key]), bound) for compare, bound in checks)
    )


def _filter_records(expected: EvalInteraction, tool_name: str, arguments: dict[str, Any], result: Any) -> Any:
    """Apply the call's ``field_filters`` to an interaction that declares its filterable fields."""
    raw_filters = arguments.get("field_filters")
    if expected.field_filters is None or not raw_filters:
        return result
    try:
        if not isinstance(raw_filters, list):
            raise _FieldFilterMismatch("field_filters must be a list")
        predicates = [_row_filter(expected.field_filters, raw_filter) for raw_filter in raw_filters]
        records = [row for row in result["records"] if all(predicate(row) for predicate in predicates)]
    except _FieldFilterMismatch as exc:
        raise EvalEnvironmentDispatchError(
            f"Eval environment cannot apply field_filters for {tool_name!r}: {exc}.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
            details={
                "actual_arguments": arguments,
                "filterable_fields": {key: field.field_id for key, field in expected.field_filters.items()},
            },
        ) from exc
    return {**result, "records": records, "total": len(records)}


def _words_match(needle: str, text: Any) -> bool:
    """The live name search: every word, or most of three or more, prefixes a word of the text."""
    words = _query_tokens(needle)
    text_words = _query_tokens(text) if isinstance(text, str) else []
    found = sum(1 for word in words if any(text_word.startswith(word) for text_word in text_words))
    return found >= len(words) - len(words) // 3


def _row_predicate(row_filter: RowFilter, value: Any) -> Callable[[dict[str, Any]], bool]:
    """Validate one row-filter argument and return the row predicate it means."""
    if row_filter.operator == "overlaps":
        if not _is_string_list(value):
            raise _FieldFilterMismatch("needs a non-empty list of strings")
        selected = bool(row_filter.values & set(value))
        return lambda _row: selected
    row_key = cast(str, row_filter.row_key)
    if row_filter.operator == "selects":
        if isinstance(value, str):
            value = [value]
        if not _is_string_list(value):
            raise _FieldFilterMismatch("needs a string or a non-empty list of strings")
        allowed = frozenset().union(*(row_filter.sets.get(item.lower(), frozenset()) for item in value))
        return lambda row: row.get(row_key) in allowed
    if row_filter.operator == "words":
        if not isinstance(value, str) or not _query_tokens(value):
            raise _FieldFilterMismatch("needs a string with at least one word")
        return lambda row: _words_match(value, row.get(row_key))
    if row_filter.operator == "in":
        if not isinstance(value, list):
            raise _FieldFilterMismatch("needs a list value")
        return lambda row: row.get(row_key) in value
    if row_filter.operator == "contains":
        if not isinstance(value, str):
            raise _FieldFilterMismatch("needs a string value")
        return lambda row: isinstance(row.get(row_key), str) and value.lower() in row[row_key].lower()
    compare = _RANGE_OPERATORS[row_filter.operator]
    bound = _filter_value(row_filter.value_type, value)
    return lambda row: (
        row.get(row_key) is not None and compare(_filter_value(row_filter.value_type, row[row_key]), bound)
    )


def _filter_rows(expected: EvalInteraction, tool_name: str, arguments: dict[str, Any], result: Any) -> Any:
    """Keep only the result rows the call's row-filter arguments select, as the live tool would."""
    declared = expected.row_filters
    if declared is None:
        return result
    try:
        predicates = [
            _row_predicate(row_filter, arguments[argument])
            for argument, row_filter in declared.arguments.items()
            if arguments.get(argument) is not None
        ]
        rows = [row for row in result[declared.rows] if all(predicate(row) for predicate in predicates)]
        if declared.clip is not None:
            rows = _clip_rows(declared.clip, arguments, rows)
        if declared.order is not None:
            rows = _order_rows(declared.order, arguments, rows)
        page: dict[str, Any] = {}
        if declared.page is not None:
            rows, page = _page_rows(declared.page, arguments, rows)
    except _FieldFilterMismatch as exc:
        raise EvalEnvironmentDispatchError(
            f"Eval environment cannot apply the row filters of {tool_name!r}: {exc}.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
            details={"actual_arguments": arguments},
        ) from exc
    total = page.pop("total", len(rows))
    return {**result, declared.rows: rows, declared.count: total, **page}


def _clip_rows(clip: RowClip, arguments: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cut each span to the call's window and drop spans left shorter than the call's minimum duration."""
    window_start = arguments.get(clip.start_argument)
    window_end = arguments.get(clip.end_argument)
    minutes = arguments.get(clip.minutes_argument)
    if minutes is None:
        minutes = clip.default_minutes
    if type(minutes) is not int or minutes < 1:
        raise _FieldFilterMismatch(f"{clip.minutes_argument} must be a positive integer")
    lower = _filter_value("date", window_start) if window_start is not None else None
    upper = _filter_value("date", window_end) if window_end is not None else None
    clipped = []
    for row in rows:
        start = _filter_value("date", row[clip.start_row])
        end = _filter_value("date", row[clip.end_row])
        start = max(start, lower) if lower is not None else start
        end = min(end, upper) if upper is not None else end
        if (end - start).total_seconds() >= minutes * 60:
            clipped.append({**row, clip.start_row: start.isoformat(), clip.end_row: end.isoformat()})
    return clipped


def _order_rows(order: RowOrder, arguments: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    direction = order.default
    for argument, directions in order.by:
        value = arguments.get(argument)
        if isinstance(value, str) and value in directions:
            direction = directions[value]
            break
    return sorted(
        rows, key=lambda row: _filter_value(order.value_type, row[order.row_key]), reverse=direction == "desc"
    )


def _page_rows(
    page: RowPage, arguments: dict[str, Any], rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    limit = arguments.get(page.limit_argument)
    if limit is None:
        limit = page.default_limit
    cursor = arguments.get(page.cursor_argument) if page.cursor_argument is not None else None
    if type(limit) is not int or limit < 1:
        raise _FieldFilterMismatch(f"{page.limit_argument} must be a positive integer")
    if cursor is not None and (not isinstance(cursor, str) or not cursor.isdigit()):
        raise _FieldFilterMismatch(f"{page.cursor_argument} is not a cursor this search returned")
    offset = int(cursor) if cursor is not None else 0
    selected = rows[offset : offset + limit]
    paging: dict[str, Any] = {"total": len(rows), page.returned_key: len(selected)}
    if page.next_cursor_key is not None:
        paging[page.next_cursor_key] = str(offset + limit) if offset + limit < len(rows) else None
    return selected, paging


def _maybe_raise_eval_environment_error(
    expected: EvalInteraction,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    if expected.raises is None:
        return
    template = expected.raises["message"]
    try:
        message = template.format(**arguments)
    except KeyError:
        message = template
    raise EvalEnvironmentDispatchError(
        message,
        tool_name=tool_name,
        error_type=expected.raises["error_type"],
    )


def _apply_interaction(
    session: _EvalSession,
    expected: EvalInteraction,
    tool_name: str,
    *,
    environment: EvalEnvironment,
    arguments: dict[str, Any],
) -> Any:
    _maybe_raise_eval_environment_error(expected, tool_name, arguments)
    if expected.access == "write" and not expected.data_updates:
        raise EvalEnvironmentDispatchError(
            f"Write tool {tool_name!r} has no supported environment data update.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_UNSUPPORTED_WRITE",
        )
    result = _filter_rows(
        expected, tool_name, arguments, _filter_records(expected, tool_name, arguments, copy.deepcopy(expected.result))
    )
    data_updates = copy.deepcopy(expected.data_updates)
    result, data_updates = _apply_task_write_echo(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        state_updates=data_updates,
        entries=_effective_task_entries(session, environment),
    )
    result, data_updates = _apply_meeting_write_echo(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        data_updates=data_updates,
    )
    result, data_updates = _apply_record_write_echo(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        data_updates=data_updates,
    )
    if expected.access == "write":
        _deep_merge_state(session.state_updates, data_updates)
    return _apply_task_state_to_result(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        session=session,
        environment=environment,
    )


def _dispatch_in_session(
    environment: EvalEnvironment,
    session: _EvalSession,
    *,
    conversation_id: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    if environment.format_version == 1:
        if session.next_interaction >= len(environment.interactions):
            raise EvalEnvironmentDispatchError(
                f"Eval interactions are exhausted for conversation {conversation_id!r}.",
                tool_name=tool_name,
                error_type="EVAL_ENVIRONMENT_EXHAUSTED",
            )
        expected = environment.interactions[session.next_interaction]
        if expected.tool != tool_name:
            raise EvalEnvironmentDispatchError(
                f"Expected eval-environment tool {expected.tool!r}, received {tool_name!r}.",
                tool_name=tool_name,
                error_type="EVAL_ENVIRONMENT_ORDER_MISMATCH",
                details={"interaction_index": session.next_interaction, "expected_tool": expected.tool},
            )
        if expected.arguments != arguments:
            raise EvalEnvironmentDispatchError(
                f"Arguments for eval-environment tool {tool_name!r} did not match ordered interaction "
                f"{session.next_interaction}: {_argument_differences(expected.arguments, arguments)}.",
                tool_name=tool_name,
                error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
                details={
                    "interaction_index": session.next_interaction,
                    "expected_arguments": expected.arguments,
                    "actual_arguments": arguments,
                },
            )
        session.next_interaction += 1
        return _apply_interaction(session, expected, tool_name, environment=environment, arguments=arguments)

    expected = _lookup_interaction(
        environment,
        tool_name,
        _resolve_environment_lookup_arguments(
            environment, _task_lookup_arguments(tool_name, arguments), tool_name=tool_name
        ),
    )
    if expected is None and tool_name == "get_task":
        return _apply_task_state_to_result(
            tool_name=tool_name, arguments=arguments, result={}, session=session, environment=environment
        )
    if expected is None:
        raise EvalEnvironmentDispatchError(
            f"No eval-environment interaction matched tool {tool_name!r}.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
            details={"actual_arguments": arguments},
        )
    return _apply_interaction(session, expected, tool_name, environment=environment, arguments=arguments)


def _validated_dispatch_environment(
    *, eval_environment: str, conversation_id: str | None, tool_name: str
) -> tuple[EvalEnvironment, str]:
    try:
        environment = _load_environment(eval_environment)
    except ValueError as exc:
        raise EvalEnvironmentDispatchError(
            str(exc),
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_SET_INVALID",
        ) from exc
    if not conversation_id:
        raise EvalEnvironmentDispatchError(
            "Eval-backed tool execution requires a conversation id.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_CONTEXT_INVALID",
        )
    if tool_name not in environment.known_tools:
        raise EvalEnvironmentDispatchError(
            f"Tool {tool_name!r} is not present in eval environment {eval_environment!r}.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_UNKNOWN_TOOL",
        )
    return environment, conversation_id


async def dispatch_eval_environment_tool(
    *,
    eval_environment: str,
    conversation_id: str | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Dispatch one mocked tool against state persisted in the current tenant database."""
    environment, conversation_id = _validated_dispatch_environment(
        eval_environment=eval_environment,
        conversation_id=conversation_id,
        tool_name=tool_name,
    )

    dispatch_error: EvalEnvironmentDispatchError | None = None
    result: Any = None
    async with get_async_session() as db_session, db_session.begin():
        statement = (
            pg_insert(EvaluationEnvironmentSession)
            .values(
                conversation_id=conversation_id,
                eval_environment=environment.eval_environment,
                environment_fingerprint=environment.fingerprint,
                next_interaction=0,
                state_updates={},
            )
            .on_conflict_do_update(
                index_elements=[EvaluationEnvironmentSession.conversation_id],
                set_={"updated_at": func.now()},
            )
            .returning(EvaluationEnvironmentSession)
        )
        persisted = (await db_session.scalars(statement)).one()
        persisted_environment = cast(str, persisted.eval_environment)
        persisted_fingerprint = cast(str, persisted.environment_fingerprint)
        if persisted_environment != environment.eval_environment or persisted_fingerprint != environment.fingerprint:
            raise EvalEnvironmentDispatchError(
                "The conversation is bound to a different version of its eval environment.",
                tool_name=tool_name,
                error_type="EVAL_ENVIRONMENT_SESSION_MISMATCH",
            )

        session = _EvalSession(
            state_updates=copy.deepcopy(persisted.state_updates),
            next_interaction=persisted.next_interaction,
        )
        try:
            result = _dispatch_in_session(
                environment,
                session,
                conversation_id=conversation_id,
                tool_name=tool_name,
                arguments=arguments,
            )
        except EvalEnvironmentDispatchError as exc:
            # Ordered fixtures consume explicit error interactions, as they did
            # before state moved from process memory into the tenant database.
            dispatch_error = exc
        persisted.state_updates = session.state_updates
        persisted.next_interaction = session.next_interaction

    if dispatch_error is not None:
        raise dispatch_error
    return result


async def eval_environment_state_snapshot(eval_environment: str, conversation_id: str) -> dict[str, Any]:
    environment = _load_environment(eval_environment)
    async with get_async_session() as db_session:
        persisted = await db_session.scalar(
            select(EvaluationEnvironmentSession).where(EvaluationEnvironmentSession.conversation_id == conversation_id)
        )
    if persisted is None:
        return copy.deepcopy(environment.initial_state)
    persisted_environment = cast(str, persisted.eval_environment)
    persisted_fingerprint = cast(str, persisted.environment_fingerprint)
    if persisted_environment != environment.eval_environment or persisted_fingerprint != environment.fingerprint:
        raise ValueError("The conversation is bound to a different version of its eval environment")
    state = copy.deepcopy(environment.initial_state)
    _deep_merge_state(state, persisted.state_updates)
    return state


def get_eval_environment_initial_state_value(eval_environment: str, key: str) -> Any:
    """Return one immutable-environment value for prompt discovery and validation."""
    return copy.deepcopy(_load_environment(eval_environment).initial_state.get(key))


def reset_eval_environment_runtime_for_testing() -> None:
    _environment_cache.clear()


__all__ = [
    "EvalEnvironmentDispatchError",
    "EvalInteraction",
    "EvalEnvironment",
    "dispatch_eval_environment_tool",
    "eval_environment_includes_tool",
    "eval_environment_live_tools",
    "eval_environment_mocked_tools",
    "eval_environment_state_snapshot",
    "get_eval_environment_initial_state_value",
    "require_eval_environment_tool_available",
    "reset_eval_environment_runtime_for_testing",
]
