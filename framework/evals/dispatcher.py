"""Dispatcher for versioned eval environments.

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
from typing import Any

from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.evals.eval_accounts import resolve_eval_account_key
from framework.exceptions import ToolExecutionError
from framework.extensions.eval_environments import (
    EvalEnvironmentArgumentPhase,
    EvalEnvironmentArgumentRequest,
    EvalEnvironmentError,
    eval_environment_registry,
)

_ENVIRONMENT_ROOT = Path(__file__).resolve().parents[2] / "eval_environments"
_SUPPORTED_FORMAT_VERSIONS = frozenset({1, 2})
_REQUIRED_ENVIRONMENT_KEYS = frozenset({"format_version", "eval_environment", "initial_state", "interactions"})
_SESSION_TTL_SECONDS = 60 * 60
_MAX_EVAL_SESSIONS = 1000
_environment_cache: dict[str, EvalEnvironment] = {}
_sessions: dict[tuple[str, str], _EvalSession] = {}
_sessions_lock = asyncio.Lock()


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


@dataclass(frozen=True, slots=True)
class EvalEnvironment:
    eval_environment: str
    format_version: int
    initial_state: dict[str, Any]
    interactions: tuple[EvalInteraction, ...]
    known_tools: frozenset[str]


@dataclass(slots=True)
class _EvalSession:
    state: dict[str, Any]
    next_interaction: int = 0
    workflow_instance_ids: set[str] = field(default_factory=set)
    last_access_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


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
    )


def _validate_environment_shape(raw: Any, *, path: Path) -> None:
    if not isinstance(raw, dict):
        raise ValueError(f"Eval environment {path} has an invalid top-level shape")
    raw_keys = set(raw)
    unknown_keys = raw_keys - _REQUIRED_ENVIRONMENT_KEYS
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
    try:
        contribution = eval_environment_registry.get(eval_environment)
        environment_root = (
            contribution.environment_root if contribution is not None else _ENVIRONMENT_ROOT / eval_environment
        )
        path = environment_root / "ENVIRONMENT.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Unknown eval environment {eval_environment!r}") from exc
    _validate_environment_shape(raw, path=path)
    format_version = raw["format_version"]
    if type(format_version) is not int or format_version not in _SUPPORTED_FORMAT_VERSIONS:
        raise ValueError(f"Eval environment {path} has unsupported format_version {format_version!r}")
    if raw["eval_environment"] != eval_environment:
        raise ValueError(f"Eval environment {path} eval_environment does not match its directory")
    if not isinstance(raw["initial_state"], dict) or not isinstance(raw["interactions"], list):
        raise ValueError(f"Eval environment {path} state/interactions must be objects/list")

    interactions = [_parse_interaction(index, item) for index, item in enumerate(raw["interactions"])]
    environment = EvalEnvironment(
        eval_environment=eval_environment,
        format_version=format_version,
        initial_state=copy.deepcopy(raw["initial_state"]),
        interactions=tuple(interactions),
        known_tools=frozenset(interaction.tool for interaction in interactions),
    )
    _environment_cache[eval_environment] = environment
    return environment


def eval_environment_includes_tool(eval_environment: str, tool_name: str) -> bool:
    """Return whether an eval environment defines stub interactions for ``tool_name``."""
    return tool_name in _load_environment(eval_environment).known_tools


def resolve_eval_environment_tool_arguments(
    *, eval_environment: str, tool_name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Apply an eval environment's pre-schema identifier mapping, when declared."""
    environment = _load_environment(eval_environment)
    contribution = eval_environment_registry.require(eval_environment)
    if contribution.key_resolver is None:
        return dict(arguments)
    resolved = contribution.key_resolver(
        EvalEnvironmentArgumentRequest(
            eval_environment=eval_environment,
            phase=EvalEnvironmentArgumentPhase.PRE_VALIDATION,
            tool_name=tool_name,
            arguments=arguments,
            initial_state=environment.initial_state,
        )
    )
    if not isinstance(resolved, Mapping):
        raise EvalEnvironmentError("eval environment key_resolver must return a mapping")
    return dict(resolved)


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


def _prune_sessions(now: float) -> None:
    expired = [key for key, session in _sessions.items() if now - session.last_access_at >= _SESSION_TTL_SECONDS]
    for key in expired:
        _sessions.pop(key, None)


async def _session_for(environment: EvalEnvironment, conversation_id: str) -> _EvalSession:
    key = (environment.eval_environment, conversation_id)
    async with _sessions_lock:
        now = time.monotonic()
        _prune_sessions(now)
        session = _sessions.get(key)
        if session is None:
            if len(_sessions) >= _MAX_EVAL_SESSIONS:
                oldest_key = min(_sessions, key=lambda candidate: _sessions[candidate].last_access_at)
                _sessions.pop(oldest_key, None)
            session = _EvalSession(state=copy.deepcopy(environment.initial_state), last_access_at=now)
            _sessions[key] = session
        else:
            session.last_access_at = now
        return session


async def get_eval_account_snapshot(
    *,
    eval_environment: str,
    conversation_id: str,
    account_id: str,
) -> dict[str, Any] | None:
    """Return the eval session account entry for ``account_id``, if present."""
    environment = _load_environment(eval_environment)
    session = await _session_for(environment, conversation_id)
    async with session.lock:
        accounts = session.state.get("accounts")
        if not isinstance(accounts, dict):
            return None
        account_key = resolve_eval_account_key(account_id, accounts=accounts)
        if account_key is None:
            return None
        account = accounts.get(account_key)
        if not isinstance(account, dict):
            return None
        snapshot = copy.deepcopy(account)
        snapshot["_eval_account_key"] = account_key
        return snapshot


async def register_eval_workflow_instance(
    *,
    eval_environment: str,
    conversation_id: str,
    workflow_instance_id: str,
) -> None:
    session = await _session_for(_load_environment(eval_environment), conversation_id)
    async with session.lock:
        session.workflow_instance_ids.add(workflow_instance_id)


async def eval_workflow_instance_exists(
    *,
    eval_environment: str,
    conversation_id: str,
    workflow_instance_id: str,
) -> bool:
    session = await _session_for(_load_environment(eval_environment), conversation_id)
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
            _query_value(arguments), interaction.match_query_contains
        )
    if interaction.match_query_contains is not None:
        return _query_contains_phrase(_query_value(arguments), interaction.match_query_contains)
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
    for key in ("emails", "meetings", "records", "tasks", "results", "items"):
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
    tool_interactions = [interaction for interaction in environment.interactions if interaction.tool == tool_name]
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
    return _select_default_interaction(defaults, arguments)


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


def _assignees_from_entry(entry: dict[str, Any]) -> list[dict[str, str]]:
    assignee_ids = entry.get("assignee_user_ids")
    if not isinstance(assignee_ids, list):
        return []
    assignees: list[dict[str, str]] = []
    for user_id in assignee_ids:
        if not isinstance(user_id, str):
            continue
        name = "Alex Morgan" if user_id == "user-alex-001" else user_id
        assignees.append({"id": user_id, "name": name})
    return assignees


def _record_from_entry(entry: dict[str, Any]) -> dict[str, str] | None:
    record_uuid = entry.get("record_uuid")
    if not isinstance(record_uuid, str):
        return None
    record_type = entry.get("record_type")
    payload: dict[str, str] = {"uuid": record_uuid}
    if isinstance(record_type, str):
        payload["type"] = record_type
    record_name = entry.get("record_name")
    if isinstance(record_name, str) and record_name:
        payload["name"] = record_name
    return payload


def _task_payload_from_entry(task_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "uuid": task_id,
        "name": entry.get("name", "Task"),
        "completedAt": entry.get("completedAt"),
        "priority": entry.get("priority", "medium"),
    }
    if due_at := entry.get("dueAt"):
        payload["dueAt"] = due_at
    if description := entry.get("description"):
        payload["description"] = description
    assignees = _assignees_from_entry(entry)
    if assignees:
        payload["assignees"] = assignees
    if record := _record_from_entry(entry):
        payload["record"] = record
    if meeting_uuid := entry.get("meeting_uuid"):
        payload["meetingUuid"] = meeting_uuid
    return payload


def _overlay_task_fields(task: dict[str, Any], entry: dict[str, Any]) -> None:
    if name := entry.get("name"):
        task["name"] = name
    if "description" in entry:
        task["description"] = entry["description"]
    if "dueAt" in entry:
        task["dueAt"] = entry["dueAt"]
    if entry.get("status") == "completed" or entry.get("completedAt"):
        task["completedAt"] = entry.get("completedAt") or task.get("completedAt")
    elif entry.get("status") == "open":
        task["completedAt"] = None
    if priority := entry.get("priority"):
        task["priority"] = priority
    assignees = _assignees_from_entry(entry)
    if assignees:
        task["assignees"] = assignees
    if "record_uuid" in entry:
        if entry["record_uuid"] is None:
            task.pop("record", None)
        elif record := _record_from_entry(entry):
            existing_record = task.get("record")
            if isinstance(existing_record, dict) and existing_record.get("uuid") == record["uuid"]:
                existing_record.update(record)
            else:
                task["record"] = record
    if "meeting_uuid" in entry:
        if entry["meeting_uuid"] is None:
            task.pop("meetingUuid", None)
        else:
            task["meetingUuid"] = entry["meeting_uuid"]


def _task_argument_mismatch(tool_name: str, arguments: dict[str, Any], message: str) -> None:
    raise EvalEnvironmentDispatchError(
        message,
        tool_name=tool_name,
        error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
        details={"actual_arguments": arguments},
    )


def _task_request_fields_from_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Map create_task / update_task request fields for environment echo-back."""
    for field_name in ("clear_record_link", "clear_meeting_link"):
        value = arguments.get(field_name)
        if value is not None and not isinstance(value, bool):
            _task_argument_mismatch(tool_name, arguments, f"{field_name} must be true or false")

    record_type = arguments.get("record_type")
    record_uuid = arguments.get("record_uuid")
    if (record_type is None) != (record_uuid is None):
        _task_argument_mismatch(tool_name, arguments, "record_type and record_uuid must be provided together")
    if arguments.get("clear_record_link") is True and (record_type is not None or record_uuid is not None):
        _task_argument_mismatch(
            tool_name,
            arguments,
            "clear_record_link cannot be combined with record_type or record_uuid",
        )
    meeting_uuid = arguments.get("meeting_uuid")
    if arguments.get("clear_meeting_link") is True and meeting_uuid is not None:
        _task_argument_mismatch(tool_name, arguments, "clear_meeting_link cannot be combined with meeting_uuid")
    if (
        tool_name == "update_task"
        and arguments.get("due_at") is not None
        and (meeting_uuid is not None or arguments.get("clear_meeting_link") is True)
    ):
        _task_argument_mismatch(
            tool_name,
            arguments,
            "due_at cannot be combined with meeting_uuid or clear_meeting_link",
        )

    fields: dict[str, Any] = {}
    if isinstance(name := arguments.get("name"), str) and name.strip():
        fields["name"] = name
    if isinstance(description := arguments.get("description"), str) and description.strip():
        fields["description"] = description
    if isinstance(due_at := arguments.get("due_at"), str) and due_at.strip():
        fields["dueAt"] = due_at
    if arguments.get("priority") in ("high", "medium", "low"):
        fields["priority"] = arguments["priority"]
    assignees = arguments.get("assignee_user_ids")
    if isinstance(assignees, list):
        cleaned = [item for item in assignees if isinstance(item, str) and item]
        if cleaned:
            fields["assignee_user_ids"] = cleaned
    if isinstance(record_uuid := arguments.get("record_uuid"), str) and record_uuid.strip():
        fields["record_uuid"] = record_uuid
    if isinstance(record_type := arguments.get("record_type"), str) and record_type.strip():
        fields["record_type"] = record_type
    if isinstance(meeting_uuid := arguments.get("meeting_uuid"), str) and meeting_uuid.strip():
        fields["meeting_uuid"] = meeting_uuid
    if arguments.get("clear_record_link") is True:
        fields["record_type"] = None
        fields["record_uuid"] = None
    if arguments.get("clear_meeting_link") is True:
        fields["meeting_uuid"] = None
    if tool_name == "update_task" and ("meeting_uuid" in fields or arguments.get("clear_meeting_link") is True):
        fields["dueAt"] = None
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


def _apply_meeting_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    data_updates: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo submitted attendees on create_meeting, matching the live tool contract."""
    if tool_name != "create_meeting" or not isinstance(result, dict):
        return result, data_updates
    emails = arguments.get("attendee_emails")
    if not isinstance(emails, list):
        return result, data_updates
    echoed = copy.deepcopy(result)
    echoed["attendeeEmails"] = [email for email in emails if isinstance(email, str)]
    echoed.setdefault("sendUpdates", "all")
    return echoed, data_updates


def _apply_task_write_echo(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    data_updates: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Echo submitted task fields in environment write responses and session state."""
    if tool_name not in {"create_task", "update_task"}:
        return result, data_updates
    request_fields = _task_request_fields_from_arguments(tool_name, arguments)
    if not request_fields:
        return result, data_updates
    if not isinstance(result, dict):
        return result, data_updates

    echoed = copy.deepcopy(result)
    updated_data = copy.deepcopy(data_updates)
    task = echoed.get("task")
    if not isinstance(task, dict):
        return echoed, updated_data

    task_id = task.get("uuid")
    if tool_name == "update_task" and isinstance(arguments.get("uuid"), str):
        task_id = arguments["uuid"]

    base_entry: dict[str, Any] = {"status": "open"}
    tasks_state = updated_data.get("tasks")
    if isinstance(tasks_state, dict) and isinstance(task_id, str) and isinstance(tasks_state.get(task_id), dict):
        base_entry = copy.deepcopy(tasks_state[task_id])
    merged_entry = {**base_entry, **request_fields}
    if tool_name == "create_task":
        merged_entry.setdefault("status", "open")

    task_record = task.get("record")
    if isinstance(task_record, dict) and isinstance(task_record.get("name"), str) and task_record["name"]:
        merged_entry["record_name"] = task_record["name"]
    elif "record_uuid" in request_fields:
        merged_entry.pop("record_name", None)

    _overlay_task_fields(task, merged_entry)
    if isinstance(tasks_state, dict) and isinstance(task_id, str):
        tasks_state[task_id] = merged_entry

    return echoed, updated_data


def _apply_task_state_to_result(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result: Any,
    session: _EvalSession,
    environment: EvalEnvironment,
) -> Any:
    if tool_name not in {"get_task", "list_tasks"} or not isinstance(result, dict):
        return result

    entries = _effective_task_entries(session, environment)

    if tool_name == "get_task":
        task_id = arguments.get("uuid")
        if not isinstance(task_id, str):
            return result
        entry = entries.get(task_id)
        if entry is None:
            return result
        merged = copy.deepcopy(result)
        task = merged.get("task")
        if isinstance(task, dict):
            _overlay_task_fields(task, entry)
        return merged

    tasks_envelope = result.get("tasks")
    if not isinstance(tasks_envelope, dict):
        return result
    tasks = tasks_envelope.get("data")
    if not isinstance(tasks, list):
        return result

    merged = copy.deepcopy(result)
    merged_envelope = merged["tasks"]
    merged_tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = task.get("uuid")
        if not isinstance(task_id, str):
            continue
        entry = entries.get(task_id)
        if entry is None:
            continue
        _overlay_task_fields(task, entry)
        seen.add(task_id)
        merged_tasks.append(task)

    for task_id, entry in entries.items():
        if task_id in seen:
            continue
        merged_tasks.append(_task_payload_from_entry(task_id, entry))

    completed_filter = arguments.get("completed")
    if completed_filter is False:
        merged_tasks = [task for task in merged_tasks if not task.get("completedAt")]
    elif completed_filter is True:
        merged_tasks = [task for task in merged_tasks if task.get("completedAt")]

    total = len(merged_tasks)
    pagination = tasks_envelope.get("pagination")
    page_limit = pagination.get("limit") if isinstance(pagination, dict) else None
    if not isinstance(page_limit, int) or isinstance(page_limit, bool) or page_limit < 1:
        page_limit = arguments.get("limit", total or 1)
    offset = arguments.get("offset", 0)
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        offset = 0
    page = merged_tasks[offset : offset + page_limit]

    merged_envelope["data"] = page
    merged_envelope["pagination"] = {
        "total": total,
        "offset": offset,
        "limit": page_limit,
    }
    return merged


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
    result = copy.deepcopy(expected.result)
    data_updates = copy.deepcopy(expected.data_updates)
    result, data_updates = _apply_task_write_echo(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        data_updates=data_updates,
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
        _deep_merge_state(session.state, data_updates)
    return _apply_task_state_to_result(
        tool_name=tool_name,
        arguments=arguments,
        result=result,
        session=session,
        environment=environment,
    )


async def dispatch_eval_environment_tool(
    *,
    eval_environment: str,
    conversation_id: str | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Return the eval-environment response; never falls through to live execution."""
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

    session = await _session_for(environment, conversation_id)
    async with session.lock:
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
                    f"Arguments for eval-environment tool {tool_name!r} did not match the ordered interaction.",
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
            _resolve_environment_lookup_arguments(environment, arguments, tool_name=tool_name),
        )
        if expected is None and tool_name == "get_task":
            task_id = arguments.get("uuid")
            if isinstance(task_id, str):
                entry = _effective_task_entries(session, environment).get(task_id)
                if entry is not None:
                    return {"task": _task_payload_from_entry(task_id, entry)}
        if expected is None:
            raise EvalEnvironmentDispatchError(
                f"No eval-environment interaction matched tool {tool_name!r}.",
                tool_name=tool_name,
                error_type="EVAL_ENVIRONMENT_ARGUMENT_MISMATCH",
                details={"actual_arguments": arguments},
            )
        return _apply_interaction(session, expected, tool_name, environment=environment, arguments=arguments)


async def eval_environment_state_snapshot(eval_environment: str, conversation_id: str) -> dict[str, Any]:
    environment = _load_environment(eval_environment)
    session = await _session_for(environment, conversation_id)
    async with session.lock:
        return copy.deepcopy(session.state)


def get_eval_environment_initial_state_value(eval_environment: str, key: str) -> Any:
    """Return one immutable-environment value for prompt discovery and validation."""
    return copy.deepcopy(_load_environment(eval_environment).initial_state.get(key))


def reset_eval_environment_runtime_for_testing() -> None:
    _environment_cache.clear()
    _sessions.clear()


__all__ = [
    "EvalEnvironmentDispatchError",
    "EvalInteraction",
    "EvalEnvironment",
    "dispatch_eval_environment_tool",
    "eval_environment_includes_tool",
    "eval_environment_state_snapshot",
    "eval_workflow_instance_exists",
    "get_eval_environment_initial_state_value",
    "register_eval_workflow_instance",
    "resolve_eval_environment_tool_arguments",
    "get_eval_account_snapshot",
    "reset_eval_environment_runtime_for_testing",
]
