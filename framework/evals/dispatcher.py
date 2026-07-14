"""Strict ordered dispatcher for versioned eval fixture worlds."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Any

from framework.exceptions import ToolExecutionError

_FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "eval_fixtures"
_SUPPORTED_FORMAT_VERSION = 1
_SESSION_TTL_SECONDS = 60 * 60
_MAX_FIXTURE_SESSIONS = 1000
_world_cache: dict[str, FixtureWorld] = {}
_sessions: dict[tuple[str, str], _FixtureSession] = {}
_sessions_lock = asyncio.Lock()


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


@dataclass(frozen=True, slots=True)
class FixtureWorld:
    fixture_set: str
    initial_state: dict[str, Any]
    interactions: tuple[FixtureInteraction, ...]
    known_tools: frozenset[str]


@dataclass(slots=True)
class _FixtureSession:
    state: dict[str, Any]
    next_interaction: int = 0
    last_access_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _exact_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field} must be a non-empty exact string")
    return value


def _load_world(fixture_set: str) -> FixtureWorld:
    cached = _world_cache.get(fixture_set)
    if cached is not None:
        return cached
    path = _FIXTURE_ROOT / fixture_set / "world.v1.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Unknown eval fixture set {fixture_set!r}") from exc
    if not isinstance(raw, dict) or set(raw) != {"format_version", "fixture_set", "initial_state", "interactions"}:
        raise ValueError(f"Fixture world {path} has an invalid top-level shape")
    if raw["format_version"] != _SUPPORTED_FORMAT_VERSION:
        raise ValueError(f"Fixture world {path} has unsupported format_version {raw['format_version']!r}")
    if raw["fixture_set"] != fixture_set:
        raise ValueError(f"Fixture world {path} fixture_set does not match its directory")
    if not isinstance(raw["initial_state"], dict) or not isinstance(raw["interactions"], list):
        raise ValueError(f"Fixture world {path} state/interactions must be objects/list")

    interactions: list[FixtureInteraction] = []
    for index, item in enumerate(raw["interactions"]):
        if not isinstance(item, dict):
            raise ValueError(f"interactions[{index}] must be an object")
        allowed = {"tool", "arguments", "result", "access", "state_updates"}
        if set(item) - allowed or not {"tool", "arguments", "result", "access"} <= set(item):
            raise ValueError(f"interactions[{index}] has an invalid shape")
        tool = _exact_string(item["tool"], f"interactions[{index}].tool")
        arguments = item["arguments"]
        access = item["access"]
        state_updates = item.get("state_updates", {})
        if not isinstance(arguments, dict) or not isinstance(state_updates, dict):
            raise ValueError(f"interactions[{index}] arguments/state_updates must be objects")
        if access not in {"read", "write"}:
            raise ValueError(f"interactions[{index}].access must be read or write")
        if access != "write" and state_updates:
            raise ValueError(f"interactions[{index}] read interaction cannot update state")
        interactions.append(
            FixtureInteraction(
                tool=tool,
                arguments=copy.deepcopy(arguments),
                result=copy.deepcopy(item["result"]),
                access=access,
                state_updates=copy.deepcopy(state_updates),
            )
        )
    world = FixtureWorld(
        fixture_set=fixture_set,
        initial_state=copy.deepcopy(raw["initial_state"]),
        interactions=tuple(interactions),
        known_tools=frozenset(interaction.tool for interaction in interactions),
    )
    _world_cache[fixture_set] = world
    return world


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


async def dispatch_fixture_tool(
    *,
    fixture_set: str,
    conversation_id: str | None,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    """Return the next exact fixture response; never falls through to live execution."""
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
                f"Arguments for fixture tool {tool_name!r} did not match the ordered interaction.",
                tool_name=tool_name,
                error_type="EVAL_FIXTURE_ARGUMENT_MISMATCH",
                details={
                    "interaction_index": session.next_interaction,
                    "expected_arguments": expected.arguments,
                    "actual_arguments": arguments,
                },
            )
        if expected.access == "write" and not expected.state_updates:
            raise FixtureDispatchError(
                f"Write tool {tool_name!r} has no fixture state transition.",
                tool_name=tool_name,
                error_type="EVAL_FIXTURE_UNFIXTURED_WRITE",
            )
        if expected.access == "write":
            session.state.update(copy.deepcopy(expected.state_updates))
        session.next_interaction += 1
        return copy.deepcopy(expected.result)


async def fixture_state_snapshot(fixture_set: str, conversation_id: str) -> dict[str, Any]:
    world = _load_world(fixture_set)
    session = await _session_for(world, conversation_id)
    async with session.lock:
        return copy.deepcopy(session.state)


def reset_fixture_runtime_for_testing() -> None:
    _world_cache.clear()
    _sessions.clear()


__all__ = [
    "FixtureDispatchError",
    "dispatch_fixture_tool",
    "fixture_state_snapshot",
    "reset_fixture_runtime_for_testing",
]
