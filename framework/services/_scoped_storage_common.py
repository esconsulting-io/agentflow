"""Shared helpers for provider-scoped storage services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
import copy
from typing import Any

from framework.database.connection import get_database
from framework.plugins.contracts import ScopeRef

DatabaseProvider = Callable[[], Awaitable[Any]]


async def default_database_provider() -> Any:
    return await get_database()


def normalize_key(value: object, field_name: str, *, max_length: int = 64) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = value.strip().lower()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    if len(normalized) > max_length:
        raise ValueError(f"{field_name} must be {max_length} characters or fewer")
    return normalized


def normalize_required_string(value: object, field_name: str, *, max_length: int = 255) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    if len(normalized) > max_length:
        raise ValueError(f"{field_name} must be {max_length} characters or fewer")
    return normalized


def normalize_optional_string(value: object, field_name: str, *, max_length: int = 255) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string when provided")
    normalized = value.strip()
    if not normalized:
        return None
    if len(normalized) > max_length:
        raise ValueError(f"{field_name} must be {max_length} characters or fewer")
    return normalized


def normalize_json_object(value: object, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return copy.deepcopy(value)


def normalize_scope_ref(ref: ScopeRef) -> ScopeRef:
    return ScopeRef(
        provider=normalize_key(ref.provider, "provider"),
        scope_type=normalize_key(ref.scope_type, "scope_type"),
        scope_id=normalize_required_string(ref.scope_id, "scope_id"),
    )


def normalize_scope_path(*, provider: str, path: list[ScopeRef] | tuple[ScopeRef, ...]) -> tuple[ScopeRef, ...]:
    normalized_provider = normalize_key(provider, "provider")
    normalized_path: list[ScopeRef] = []
    seen: set[tuple[str, str, str]] = set()

    for ref in path:
        normalized_ref = normalize_scope_ref(ref)
        if normalized_ref.provider != normalized_provider:
            raise ValueError("path scope providers must match provider")
        key = (normalized_ref.provider, normalized_ref.scope_type, normalized_ref.scope_id)
        if key in seen:
            continue
        seen.add(key)
        normalized_path.append(normalized_ref)

    return tuple(normalized_path)


def normalize_string_list(values: Sequence[object] | None, field_name: str) -> list[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field_name} must be a sequence of strings")

    normalized_values: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = normalize_required_string(value, field_name)
        if normalized in seen:
            continue
        seen.add(normalized)
        normalized_values.append(normalized)
    return normalized_values
