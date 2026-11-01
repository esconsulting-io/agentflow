"""Dispatcher for versioned eval fixture worlds.

format_version 1: strict ordered matching per conversation session.
format_version 2: lookup matching by tool + arguments (exact, partial, or default).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import time
from typing import Any, NoReturn

from framework.evals.builtin_fixture_sets import register_builtin_eval_fixture_sets
from framework.evals.fixture_accounts import resolve_fixture_account_key
from framework.exceptions import ToolExecutionError
from framework.extensions.eval_fixture_sets import (
    EvalFixtureArgumentPhase,
    EvalFixtureArgumentRequest,
    EvalFixtureSetError,
    eval_fixture_set_registry,
)

_FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "eval_fixtures"
_SUPPORTED_FORMAT_VERSIONS = frozenset({1, 2})
_REQUIRED_WORLD_KEYS = frozenset({"format_version", "fixture_set", "initial_state", "interactions"})
_ALLOWED_WORLD_KEYS = _REQUIRED_WORLD_KEYS
_SESSION_TTL_SECONDS = 60 * 60
_MAX_FIXTURE_SESSIONS = 1000
_world_cache: dict[str, FixtureWorld] = {}
_sessions: dict[tuple[str, str], _FixtureSession] = {}
_sessions_lock = asyncio.Lock()


def _argument_differences(expected: dict[str, Any], actual: dict[str, Any]) -> str:
    """Name each argument whose value differs, as ``name expected <json>, got <json>`` (``absent`` when missing)."""

    def render(arguments: dict[str, Any], name: str) -> str:
        return json.dumps(arguments[name], sort_keys=True) if name in arguments else "absent"

    return "; ".join(
        f"{name} expected {render(expected, name)}, got {render(actual, name)}"
        for name in sorted(expected.keys() | actual.keys())
        if name not in expected or name not in actual or expected[name] != actual[name]
    )


class FixtureDispatchError(ToolExecutionError):
    """A fail-closed fixture matching or policy error."""

    def __init__(self, message: str, *, tool_name: str, error_type: str, details: dict[str, Any] | None = None):
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details or {},
            is_retryable=False,
            error_type=error_type,
        )


@dataclass(frozen=True, slots=True)
class FixtureInteraction:
    tool: str
    arguments: dict[str, Any]
    result: Any
    access: str
    state_updates: dict[str, Any] = field(default_factory=dict)
    match_arguments: dict[str, Any] | None = None
    match_query_contains: str | None = None
    is_default: bool = False
    raises: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class FixtureWorld:
    fixture_set: str
    format_version: int
    initial_state: dict[str, Any]
    interactions: tuple[FixtureInteraction, ...]
    known_tools: frozenset[str]


@dataclass(slots=True)
class _FixtureSession:
    state: dict[str, Any]
    next_interaction: int = 0
    workflow_instance_ids: set[str] = field(default_factory=set)
    last_access_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _exact_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty exact string")
    return value


def _parse_interaction(index: int, item: dict[str, Any]) -> FixtureInteraction:
    allowed = {
        "tool",
        "arguments",
        "result",
        "access",
        "state_updates",
        "match_arguments",
        "match_query_contains",
        "is_default",
        "raises",
    }
    if set(item) - allowed or not {"tool", "arguments", "result", "access"} <= set(item):
        raise ValueError(f"interactions[{index}] has an invalid shape")
    tool = _exact_string(item["tool"], f"interactions[{index}].tool")
    arguments = item["arguments"]
    access = item["access"]
    state_updates = item.get("state_updates", {})
    match_arguments = item.get("match_arguments")
    match_query_contains = item.get("match_query_contains")
    is_default = bool(item.get("is_default", False))
    if not isinstance(arguments, dict) or not isinstance(state_updates, dict):
        raise ValueError(f"interactions[{index}] arguments/state_updates must be objects")
    if match_arguments is not None and not isinstance(match_arguments, dict):
        raise ValueError(f"interactions[{index}] match_arguments must be an object")
    if match_query_contains is not None:
        match_query_contains = _exact_string(
            match_query_contains,
            f"interactions[{index}].match_query_contains",
        )
    if access not in {"read", "write"}:
        raise ValueError(f"interactions[{index}].access must be read or write")
    if access != "write" and state_updates:
        raise ValueError(f"interactions[{index}] read interaction cannot update state")
    if is_default and arguments.get("_default") is not True:
        arguments = {**arguments, "_default": True}
    raises = item.get("raises")
    if raises is not None:
        if not isinstance(raises, dict) or not isinstance(raises.get("error_type"), str):
            raise ValueError(f"interactions[{index}] raises must include error_type")
        if not isinstance(raises.get("message"), str):
            raise ValueError(f"interactions[{index}] raises must include message")
    return FixtureInteraction(
        tool=tool,
        arguments=copy.deepcopy(arguments),
        result=copy.deepcopy(item["result"]),
        access=access,
        state_updates=copy.deepcopy(state_updates),
        match_arguments=copy.deepcopy(match_arguments) if match_arguments is not None else None,
        match_query_contains=match_query_contains,
        is_default=is_default or arguments.get("_default") is True,
        raises=copy.deepcopy(raises) if raises is not None else None,
    )


def _validate_world_shape(raw: Any, *, path: Path) -> None:
    if not isinstance(raw, dict):
        raise ValueError(f"Fixture world {path} has an invalid top-level shape")
    raw_keys = set(raw)
    unknown_keys = raw_keys - _ALLOWED_WORLD_KEYS
    if unknown_keys:
        raise ValueError(f"Fixture world {path} has an invalid top-level shape (unknown keys: {sorted(unknown_keys)})")
    missing_keys = _REQUIRED_WORLD_KEYS - raw_keys
    if missing_keys:
        raise ValueError(
            f"Fixture world {path} has an invalid top-level shape (missing required keys: {sorted(missing_keys)})"
        )


def _load_world(fixture_set: str) -> FixtureWorld:
    cached = _world_cache.get(fixture_set)
    if cached is not None:
        return cached
    register_builtin_eval_fixture_sets()
    try:
        contribution = eval_fixture_set_registry.get(fixture_set)
        fixture_root = contribution.fixture_root if contribution is not None else _FIXTURE_ROOT / fixture_set
        path = fixture_root / "world.v1.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Unknown eval fixture set {fixture_set!r}") from exc
    _validate_world_shape(raw, path=path)
    format_version = raw["format_version"]
    if format_version not in _SUPPORTED_FORMAT_VERSIONS:
        raise ValueError(f"Fixture world {path} has unsupported format_version {format_version!r}")
    if raw["fixture_set"] != fixture_set:
        raise ValueError(f"Fixture world {path} fixture_set does not match its directory")
    if not isinstance(raw["initial_state"], dict) or not isinstance(raw["interactions"], list):
        raise ValueError(f"Fixture world {path} state/interactions must be objects/list")

    interactions = [_parse_interaction(index, item) for index, item in enumerate(raw["interactions"])]
    world = FixtureWorld(
        fixture_set=fixture_set,
        format_version=format_version,
        initial_state=copy.deepcopy(raw["initial_state"]),
        interactions=tuple(interactions),
        known_tools=frozenset(interaction.tool for interaction in interactions),
    )
    _world_cache[fixture_set] = world
    return world


def fixture_set_includes_tool(fixture_set: str, tool_name: str) -> bool:
    """Return whether a fixture world defines stub interactions for ``tool_name``."""
    return tool_name in _load_world(fixture_set).known_tools


def resolve_fixture_tool_arguments(*, fixture_set: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Apply a fixture pack's pre-schema identifier mapping, when declared."""
    world = _load_world(fixture_set)
    contribution = eval_fixture_set_registry.require(fixture_set)
    if contribution.key_resolver is None:
        return dict(arguments)
    resolved = contribution.key_resolver(
        EvalFixtureArgumentRequest(
            fixture_set=fixture_set,
            phase=EvalFixtureArgumentPhase.PRE_VALIDATION,
            tool_name=tool_name,
            arguments=arguments,
            initial_state=world.initial_state,
        )
    )
    if not isinstance(resolved, Mapping):
        raise EvalFixtureSetError("eval fixture key_resolver must return a mapping")
    return dict(resolved)


def _normalize_fixture_lookup_arguments(
    world: FixtureWorld,
    arguments: dict[str, Any],
    *,
    tool_name: str = "",
) -> dict[str, Any]:
    """Map canonical eval UUIDs back to fixture keys for interaction lookup."""
    contribution = eval_fixture_set_registry.get(world.fixture_set)
    if contribution is None or contribution.key_resolver is None:
        return dict(arguments)
    resolved = contribution.key_resolver(
        EvalFixtureArgumentRequest(
            fixture_set=world.fixture_set,
            phase=EvalFixtureArgumentPhase.LOOKUP,
            tool_name=tool_name,
            arguments=arguments,
            initial_state=world.initial_state,
        )
    )
    if not isinstance(resolved, Mapping):
        raise EvalFixtureSetError("eval fixture key_resolver must return a mapping")
    return dict(resolved)


def _prune_sessions(now: float) -> None:
    expired = [key for key, session in _sessions.items() if now - session.last_access_at >= _SESSION_TTL_SECONDS]
    for key in expired:
        _sessions.pop(key, None)


async def _session_for(world: FixtureWorld, conversation_id: str) -> _FixtureSession:
    key = (world.fixture_set, conversation_id)
    async with _sessions_lock:
        now = time.monotonic()
        _prune_sessions(now)
        session = _sessions.get(key)
        if session is None:
            if len(_sessions) >= _MAX_FIXTURE_SESSIONS:
                oldest_key = min(_sessions, key=lambda candidate: _sessions[candidate].last_access_at)
                _sessions.pop(oldest_key, None)
            session = _FixtureSession(state=copy.deepcopy(world.initial_state), last_access_at=now)
            _sessions[key] = session
        else:
            session.last_access_at = now
        return session


async def get_fixture_account_snapshot(
    *,
    fixture_set: str,
    conversation_id: str,
    account_id: str,
) -> dict[str, Any] | None:
    """Return the fixture session account entry for ``account_id``, if present."""
    try:
        world = _load_world(fixture_set)
    except ValueError:
        return None
    session = await _session_for(world, conversation_id)
    async with session.lock:
        accounts = session.state.get("accounts")
        if not isinstance(accounts, dict):
            return None
        account_key = resolve_fixture_account_key(account_id, accounts=accounts)
        if account_key is None:
            return None
        account = accounts.get(account_key)
        if not isinstance(account, dict):
            return None
        snapshot = copy.deepcopy(account)
        snapshot["_fixture_account_key"] = account_key
        return snapshot


async def register_fixture_workflow_instance(
    *,
    fixture_set: str,
    conversation_id: str,
    workflow_instance_id: str,
) -> None:
    session = await _session_for(_load_world(fixture_set), conversation_id)
    async with session.lock:
        session.workflow_instance_ids.add(workflow_instance_id)


async def fixture_workflow_instance_exists(
    *,
    fixture_set: str,
    conversation_id: str,
    workflow_instance_id: str,
) -> bool:
    session = await _session_for(_load_world(fixture_set), conversation_id)
    async with session.lock:
        return workflow_instance_id in session.workflow_instance_ids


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


def _is_literal_exact_argument_match(interaction: FixtureInteraction, arguments: dict[str, Any]) -> bool:
    """Return True only for genuine exact-argument matches, not empty placeholders."""
    if interaction.arguments != arguments:
        return False
    if arguments:
        return True
    # v2 worlds use empty arguments as placeholders for lookup/default rules.
    return (
        interaction.match_query_contains is None and interaction.match_arguments is None and not interaction.is_default
    )


def _matches_lookup(interaction: FixtureInteraction, tool_name: str, arguments: dict[str, Any]) -> bool:
    if interaction.tool != tool_name or interaction.is_default:
        return False
    if _is_literal_exact_argument_match(interaction, arguments):
        return True
    if interaction.match_arguments is not None:
        if not all(arguments.get(key) == value for key, value in interaction.match_arguments.items()):
            return False
        return interaction.match_query_contains is None or _query_contains_phrase(
            _query_value(arguments), interaction.match_query_contains
        )
    if interaction.match_query_contains is not None:
        return _query_contains_phrase(_query_value(arguments), interaction.match_query_contains)
    return False


def _interaction_outcome_key(interaction: FixtureInteraction) -> str:
    """Stable key for comparing whether two lookup rules produce the same fixture outcome."""
    payload = {
        "access": interaction.access,
        "result": interaction.result,
        "state_updates": interaction.state_updates,
    }
    return json.dumps(payload, sort_keys=True, default=str)


def _is_empty_search_result(result: Any) -> bool:
    """True when a fixture interaction intentionally returns no search hits."""
    if not isinstance(result, dict):
        return False
    if result.get("count") == 0:
        return True
    for key in ("emails", "meetings", "records", "tasks", "results", "items", "sources"):
        value = result.get(key)
        if isinstance(value, list) and len(value) == 0:
            return True
    return False


def _lookup_specificity(interaction: FixtureInteraction) -> tuple[int, int, int]:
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


def _matches_arguments(interaction: FixtureInteraction, arguments: dict[str, Any]) -> bool:
    if interaction.match_arguments is None:
        return True
    return all(arguments.get(key) == value for key, value in interaction.match_arguments.items())


def _blocked_lookup_matches(
    interactions: list[FixtureInteraction],
    arguments: dict[str, Any],
) -> list[FixtureInteraction]:
    """Find known lookup intents whose required match arguments do not match."""
    blocked: list[FixtureInteraction] = []
    query = _query_value(arguments)
    for interaction in interactions:
        if interaction.is_default or interaction.match_arguments is None:
            continue
        if interaction.match_query_contains is None:
            continue
        if interaction.match_query_contains.lower() not in query:
            continue
        if not _matches_arguments(interaction, arguments):
            blocked.append(interaction)
    return blocked


def _select_default_interaction(
    defaults: list[FixtureInteraction],
    arguments: dict[str, Any],
) -> FixtureInteraction | None:
    matching = [interaction for interaction in defaults if _matches_arguments(interaction, arguments)]
    if not matching:
        return None
    return max(
        matching,
        key=lambda interaction: len(interaction.match_arguments or {}),
    )


def _lookup_interaction(
    world: FixtureWorld,
    tool_name: str,
    arguments: dict[str, Any],
) -> FixtureInteraction | None:
    exact: FixtureInteraction | None = None
    partial_matches: list[FixtureInteraction] = []
    defaults: list[FixtureInteraction] = []
    tool_interactions = [interaction for interaction in world.interactions if interaction.tool == tool_name]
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
        raise FixtureDispatchError(
            f"Multiple fixture interactions matched tool {tool_name!r}.",
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_AMBIGUOUS_MATCH",
            details={"actual_arguments": arguments, "match_count": len(partial_matches)},
        )
    blocked_matches = _blocked_lookup_matches(
        tool_interactions,
        arguments,
    )
    if blocked_matches and not (tool_name == "get_account_information" and _has_explicit_entity_lookup(arguments)):
        required_arguments = sorted(
            {key for interaction in blocked_matches for key in (interaction.match_arguments or {})}
        )
        raise FixtureDispatchError(
            f"Fixture interaction matched tool {tool_name!r} but required match arguments were missing or incorrect.",
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_ARGUMENT_MISMATCH",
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
        return FixtureInteraction(
            tool=tool_name,
            arguments={},
            result={"account": None, "key_contacts": [], "found": False},
            access="read",
        )
    return _select_default_interaction(defaults, arguments)


def _deep_merge_state(target: dict[str, Any], updates: dict[str, Any]) -> None:
    """Merge nested fixture state updates without replacing sibling collection entries."""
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
    session: _FixtureSession,
    world: FixtureWorld,
) -> dict[str, dict[str, Any]]:
    """Merge initial fixture tasks with session writes and deletions."""
    base = copy.deepcopy(world.initial_state.get("tasks") or {})
    if not isinstance(base, dict):
        base = {}
    updates = session.state.get("tasks")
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
    for task_id in _deleted_task_ids(session.state):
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
        {"user_id": user_id, "name": "Alex Morgan" if user_id == "user-alex-001" else user_id}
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
    raise FixtureDispatchError(
        message,
        tool_name=tool_name,
        error_type="EVAL_FIXTURE_ARGUMENT_MISMATCH",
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
    fields: dict[str, Any] = {"status": "open"}
    for source, target in (("name", "name"), ("description", "description"), ("due_date", "dueAt")):
        if isinstance(value := item.get(source), str) and value.strip():
            fields[target] = value
    if item.get("priority") in ("high", "medium", "low"):
        fields["priority"] = item["priority"]
    assignees = item.get("assignee_user_ids")
    fields["assignee_user_ids"] = (
        [user for user in assignees if isinstance(user, str) and user]
        if isinstance(assignees, list)
        else ["user-alex-001"]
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
    """Normalize update_record / update_record_field request fields for fixture echo-back."""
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
    state_updates: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo submitted record fields in fixture write responses and session state."""
    if tool_name not in {"update_record", "update_record_field"}:
        return result, state_updates
    request_fields = _record_fields_from_arguments(tool_name, arguments)
    if not request_fields:
        return result, state_updates
    if not isinstance(result, dict):
        return result, state_updates

    echoed = copy.deepcopy(result)
    echoed_state = copy.deepcopy(state_updates)

    record_id = arguments.get("record_id")
    if not isinstance(record_id, str):
        record_id = echoed.get("record_id")

    object_type = arguments.get("object_type")
    if not isinstance(object_type, str) or object_type not in _RECORD_OBJECT_TYPES:
        for candidate in _RECORD_OBJECT_TYPES:
            if candidate in echoed_state:
                object_type = candidate
                break

    record = echoed.get("record")
    if isinstance(record, dict):
        record.update(request_fields)
    elif isinstance(record_id, str):
        echoed["record"] = {"id": record_id, **request_fields}

    if isinstance(object_type, str) and isinstance(record_id, str):
        bucket = echoed_state.setdefault(object_type, {})
        if not isinstance(bucket, dict):
            bucket = {}
            echoed_state[object_type] = bucket
        entry = bucket.get(record_id)
        if isinstance(entry, dict):
            entry.update(request_fields)
        else:
            bucket[record_id] = copy.deepcopy(request_fields)

    if tool_name == "update_record_field" and "value" in arguments:
        echoed["value"] = arguments["value"]

    return echoed, echoed_state


def _apply_meeting_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    state_updates: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo submitted attendees on create_meeting, matching the live tool contract."""
    if tool_name != "create_meeting" or not isinstance(result, dict):
        return result, state_updates
    emails = arguments.get("attendee_emails")
    if not isinstance(emails, list):
        return result, state_updates
    echoed = copy.deepcopy(result)
    echoed["attendeeEmails"] = [email for email in emails if isinstance(email, str)]
    echoed.setdefault("sendUpdates", "all")
    return echoed, state_updates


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
            entry = {**(tasks_state.get(task_id) or {}), **_new_task_fields(tool_name, arguments, item)}
            fixture_record = row.get("record")
            if isinstance(fixture_record, dict) and fixture_record.get("uuid") == entry.get("record_uuid"):
                entry["record_name"] = fixture_record.get("name")
            tasks_state[task_id] = entry
            _overlay_task_fields(row, entry)
            rows.append(row)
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
    session: _FixtureSession,
    world: FixtureWorld,
) -> Any:
    """Serve ``get_task`` / ``search_tasks`` from the session's current tasks, in the live result shapes."""
    if tool_name not in {"get_task", "search_tasks"} or not isinstance(result, dict):
        return result
    entries = _effective_task_entries(session, world)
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


def _maybe_raise_fixture_error(
    expected: FixtureInteraction,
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
    raise FixtureDispatchError(
        message,
        tool_name=tool_name,
        error_type=expected.raises["error_type"],
    )


def _apply_interaction(
    session: _FixtureSession,
    expected: FixtureInteraction,
    tool_name: str,
    *,
    world: FixtureWorld,
    arguments: dict[str, Any],
) -> Any:
    _maybe_raise_fixture_error(expected, tool_name, arguments)
    if expected.access == "write" and not expected.state_updates:
        raise FixtureDispatchError(
            f"Write tool {tool_name!r} has no fixture state transition.",
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_UNFIXTURED_WRITE",
        )
    result = copy.deepcopy(expected.result)
    state_updates = copy.deepcopy(expected.state_updates)
    result, state_updates = _apply_task_write_echo(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        state_updates=state_updates,
        entries=_effective_task_entries(session, world),
    )
    result, state_updates = _apply_meeting_write_echo(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        state_updates=state_updates,
    )
    result, state_updates = _apply_record_write_echo(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        state_updates=state_updates,
    )
    if expected.access == "write":
        _deep_merge_state(session.state, state_updates)
    return _apply_task_state_to_result(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        session=session,
        world=world,
    )


async def dispatch_fixture_tool(
    *,
    fixture_set: str,
    conversation_id: str | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Return the fixture response; never falls through to live execution."""
    try:
        world = _load_world(fixture_set)
    except ValueError as exc:
        raise FixtureDispatchError(
            str(exc),
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_SET_INVALID",
        ) from exc
    if not conversation_id:
        raise FixtureDispatchError(
            "Fixture-backed tool execution requires a conversation id.",
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_CONTEXT_INVALID",
        )
    if tool_name not in world.known_tools:
        raise FixtureDispatchError(
            f"Tool {tool_name!r} is not present in fixture set {fixture_set!r}.",
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_UNKNOWN_TOOL",
        )

    session = await _session_for(world, conversation_id)
    async with session.lock:
        if world.format_version == 1:
            if session.next_interaction >= len(world.interactions):
                raise FixtureDispatchError(
                    f"Fixture interactions are exhausted for conversation {conversation_id!r}.",
                    tool_name=tool_name,
                    error_type="EVAL_FIXTURE_EXHAUSTED",
                )
            expected = world.interactions[session.next_interaction]
            if expected.tool != tool_name:
                raise FixtureDispatchError(
                    f"Expected fixture tool {expected.tool!r}, received {tool_name!r}.",
                    tool_name=tool_name,
                    error_type="EVAL_FIXTURE_ORDER_MISMATCH",
                    details={"interaction_index": session.next_interaction, "expected_tool": expected.tool},
                )
            if expected.arguments != arguments:
                raise FixtureDispatchError(
                    f"Arguments for fixture tool {tool_name!r} did not match ordered interaction "
                    f"{session.next_interaction}: {_argument_differences(expected.arguments, arguments)}.",
                    tool_name=tool_name,
                    error_type="EVAL_FIXTURE_ARGUMENT_MISMATCH",
                    details={
                        "interaction_index": session.next_interaction,
                        "expected_arguments": expected.arguments,
                        "actual_arguments": arguments,
                    },
                )
            session.next_interaction += 1
            return _apply_interaction(session, expected, tool_name, world=world, arguments=arguments)

        expected = _lookup_interaction(
            world,
            tool_name,
            _normalize_fixture_lookup_arguments(
                world, _task_lookup_arguments(tool_name, arguments), tool_name=tool_name
            ),
        )
        if expected is None and tool_name == "get_task":
            return _apply_task_state_to_result(
                tool_name=tool_name, arguments=arguments, result={}, session=session, world=world
            )
        if expected is None:
            raise FixtureDispatchError(
                f"No fixture interaction matched tool {tool_name!r}.",
                tool_name=tool_name,
                error_type="EVAL_FIXTURE_ARGUMENT_MISMATCH",
                details={"actual_arguments": arguments},
            )
        return _apply_interaction(session, expected, tool_name, world=world, arguments=arguments)


async def fixture_state_snapshot(fixture_set: str, conversation_id: str) -> dict[str, Any]:
    world = _load_world(fixture_set)
    session = await _session_for(world, conversation_id)
    async with session.lock:
        return copy.deepcopy(session.state)


def get_fixture_initial_state_value(fixture_set: str, key: str) -> Any:
    """Return one immutable-world value for prompt discovery and validation."""
    return copy.deepcopy(_load_world(fixture_set).initial_state.get(key))


def reset_fixture_runtime_for_testing() -> None:
    _world_cache.clear()
    _sessions.clear()


__all__ = [
    "FixtureDispatchError",
    "FixtureInteraction",
    "FixtureWorld",
    "dispatch_fixture_tool",
    "fixture_set_includes_tool",
    "fixture_state_snapshot",
    "fixture_workflow_instance_exists",
    "get_fixture_initial_state_value",
    "register_fixture_workflow_instance",
    "resolve_fixture_tool_arguments",
    "get_fixture_account_snapshot",
    "reset_fixture_runtime_for_testing",
]
