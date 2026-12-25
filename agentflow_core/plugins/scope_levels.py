"""Read scope directory declarations without consulting individual scope options."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.content_sources.registry import ExtensionReport
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.validation import is_exact_str


@dataclass(frozen=True, slots=True)
class ScopeLevel:
    """Level capabilities only. None means unstated. Never authorizes a person."""

    id: str
    label: str
    parent: str | None = None
    can_enter: bool | None = None
    can_grant: bool | None = None
    can_create: bool | None = None


class ScopeLevelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str | None = None
    parent_level_id: str | None = None
    required: bool = True
    placeholder: str | None = None
    search_placeholder: str | None = None
    empty_label: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    can_enter: bool | None = None
    can_grant: bool | None = None
    can_create: bool | None = None


def titleize(value: str) -> str:
    return " ".join(part.capitalize() for part in value.replace("_", "-").replace(":", "-").split("-") if part) or value


def _mapping_get(raw: object, keys: tuple[str, ...]) -> Any:
    if isinstance(raw, Mapping):
        for key in keys:
            if key in raw:
                return raw[key]
        return None
    for key in keys:
        value = getattr(raw, key, None)
        if value is not None:
            return value
    return None


def string_value(raw: object, keys: tuple[str, ...]) -> str | None:
    value = _mapping_get(raw, keys)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _bool_value(raw: object, keys: tuple[str, ...]) -> bool | None:
    value = _mapping_get(raw, keys)
    return value if isinstance(value, bool) else None


def _dict_value(raw: object, keys: tuple[str, ...]) -> dict[str, Any]:
    value = _mapping_get(raw, keys)
    return dict(value) if isinstance(value, Mapping) else {}


def provider_metadata(provider: object) -> dict[str, Any]:
    metadata = getattr(provider, "metadata", None)
    if isinstance(metadata, Mapping):
        return dict(metadata)
    provider_metadata = getattr(provider, "provider_metadata", None)
    if isinstance(provider_metadata, Mapping):
        return dict(provider_metadata)
    return {}


def _coerce_scope_level(raw: object) -> ScopeLevelResponse | None:
    if isinstance(raw, ScopeLevel):
        return ScopeLevelResponse(
            id=raw.id,
            label=raw.label,
            parent_level_id=raw.parent,
            can_enter=raw.can_enter,
            can_grant=raw.can_grant,
            can_create=raw.can_create,
        )
    if isinstance(raw, str):
        level_id = raw.strip()
        if not level_id:
            return None
        return ScopeLevelResponse(id=level_id, label=titleize(level_id))

    level_id = string_value(raw, ("id", "level_id", "scope_type", "type", "key", "name"))
    if level_id is None:
        return None
    label = string_value(raw, ("label", "display_label", "display_name", "name")) or titleize(level_id)
    required = _bool_value(raw, ("required", "is_required"))
    return ScopeLevelResponse(
        id=level_id,
        label=label,
        description=string_value(raw, ("description", "summary")),
        parent_level_id=string_value(raw, ("parent_level_id", "parent_level", "parent_id")),
        required=required if required is not None else True,
        placeholder=string_value(raw, ("placeholder",)),
        search_placeholder=string_value(raw, ("search_placeholder", "search_placeholder_text")),
        empty_label=string_value(raw, ("empty_label",)),
        metadata=_dict_value(raw, ("metadata",)),
    )


def _raw_levels(provider: object) -> object:
    raw_levels = getattr(provider, "scope_levels", None)
    if raw_levels is None:
        raw_levels = getattr(provider, "levels", None)
    if raw_levels is None:
        metadata = provider_metadata(provider)
        raw_levels = metadata.get("scope_levels") or metadata.get("levels")

    return raw_levels


def provider_levels(provider: object) -> list[ScopeLevelResponse]:
    raw_levels = _raw_levels(provider)
    levels = [_coerce_scope_level(raw) for raw in raw_levels] if isinstance(raw_levels, list | tuple) else []
    return [level for level in levels if level is not None] or [ScopeLevelResponse(id="scope", label="Scope")]


def member_levels(provider_id: str, provider: object) -> list[ScopeLevelResponse]:
    """An admin-only directory must explicitly opt into principal-filtered discovery."""
    raw = _raw_levels(provider)
    if not isinstance(raw, list | tuple):
        return []
    # Properties may have been unavailable during registration. Validate the same snapshot we expose.
    _validate_declarations(provider_id, raw, owner=type(provider).__name__)
    if not all(isinstance(level, ScopeLevel) and level.can_enter is not None for level in raw):
        return []
    if not any(level.can_enter is True for level in raw):
        return []
    return [parsed for level in raw if (parsed := _coerce_scope_level(level)) is not None]


def validate_scope_levels(provider_id: str, provider: object, *, report: ExtensionReport | None = None) -> None:
    """Validate only typed declarations, including their paths through mixed directories."""
    owner = type(provider).__name__
    try:
        raw_levels = _raw_levels(provider)
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: provider errors may contain client secrets
    except Exception as exc:  # noqa: BLE001 - legacy properties may depend on request-time state
        if report is not None:
            report.unused.add(f"{owner} declarations are unreadable ({type(exc).__name__}). Check scope_levels.")
        else:
            get_logger().warning(f"Skipping scope level validation for {provider_id!r}: {type(exc).__name__}")
        return

    _validate_declarations(provider_id, raw_levels, owner=owner, report=report)


def _validate_declarations(
    provider_id: str, raw_levels: object, *, owner: str, report: ExtensionReport | None = None
) -> None:
    prefix = f"Scope directory {provider_id!r} level"
    if isinstance(raw_levels, ScopeLevel):
        raise ValueError(f"{prefix} {raw_levels.id!r}: use a list or tuple of ScopeLevel declarations")
    if not isinstance(raw_levels, list | tuple) or not raw_levels:
        if report is not None:
            report.unused.add(
                f"{owner}.scope_levels is missing or unreadable. Declare a nonempty list of levels with IDs."
            )
        return

    typed = [level for level in raw_levels if isinstance(level, ScopeLevel)]
    if not typed and report is None:
        return

    for level in typed:
        if not is_exact_str(level.id) or not is_exact_str(level.label):
            raise ValueError(f"{prefix} {level.id!r}: expected nonblank id and label without surrounding whitespace")
        if level.parent is not None and not is_exact_str(level.parent):
            raise ValueError(f"{prefix} {level.id!r}: invalid parent {level.parent!r}")
        for rule in ("can_enter", "can_grant", "can_create"):
            value = getattr(level, rule)
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{prefix} {level.id!r}: {rule} must be a boolean or None")

    parents: dict[str, str | None] = {}
    duplicates: set[str] = set()
    for index, raw in enumerate(raw_levels):
        try:
            parsed = _coerce_scope_level(raw)
        except Exception:  # noqa: BLE001 - only legacy-only directories skipped parsing before diagnostics
            if typed:
                raise
            parsed = None
        if parsed is None:
            if report is not None:
                report.unused.add(f"{owner}.scope_levels[{index}] is unreadable. Supply a nonempty string ID.")
            continue
        if report is not None:
            report.add("scope level", f"{provider_id}/{index}")
        if parsed.id in parents:
            duplicates.add(parsed.id)
        parents[parsed.id] = parsed.parent_level_id

    checked: set[str] = set()
    for level in typed:
        path: set[str] = set()
        current: str | None = level.id
        while current is not None and current not in checked:
            if current in duplicates:
                raise ValueError(f"{prefix} {level.id!r}: duplicate id {current!r}")
            if current not in parents:
                raise ValueError(f"{prefix} {level.id!r}: missing parent {current!r}")
            if current in path:
                raise ValueError(f"{prefix} {level.id!r}: parent cycle at {current!r}")
            path.add(current)
            current = parents[current]
        checked.update(path)


def management_levels(provider_id: str, provider: object) -> tuple[ScopeLevel, ...]:
    """Require an unambiguous typed hierarchy for the optional management surface."""
    raw = _raw_levels(provider)
    if not isinstance(raw, list | tuple) or not all(isinstance(level, ScopeLevel) for level in raw):
        return ()
    levels = tuple(raw)
    _validate_declarations(provider_id, levels, owner=type(provider).__name__)
    return levels
