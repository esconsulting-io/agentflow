"""Owner scope for skills, artifact types, prompt blocks and knowledge bases.

An ownerless definition is tenant-wide: every caller reads it, and a caller with no selected scope or with the
directory root selected manages it. An owned definition belongs to one scope below the root: a caller whose selected
path contains that scope reads it, and only a caller with exactly that scope selected manages it. A definition created
with no selection or at the root is ownerless; one created below the root is owned by the selected leaf.

Availability bindings can narrow access; they never transfer ownership.
"""

from collections.abc import Mapping, Sequence
from typing import cast

from agentflow_core.plugins.contracts import ScopeRef


def scope_refs_from_runtime_path(path: object) -> tuple[ScopeRef, ...]:
    """Parse a signed runtime path; invalid or mixed-provider paths deny all."""
    if not isinstance(path, Sequence) or isinstance(path, (str, bytes)):
        return ()
    refs: list[ScopeRef] = []
    allowed_keys = {"provider", "scopeType", "scopeId", "displayName", "description", "parent", "metadata"}
    for raw in path:
        if not isinstance(raw, Mapping):
            return ()
        if set(raw) - allowed_keys:
            return ()
        values = (raw.get("provider"), raw.get("scopeType"), raw.get("scopeId"))
        if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
            return ()
        provider, scope_type, scope_id = (cast(str, value) for value in values)
        try:
            refs.append(ScopeRef(provider=provider, scope_type=scope_type, scope_id=scope_id))
        except ValueError:
            return ()
    if not refs or len(set(refs)) != len(refs):
        return ()
    if any(ref.provider != refs[0].provider for ref in refs):
        return ()
    return tuple(refs)


def owner_is_readable(owner: ScopeRef | None, selected_path: tuple[ScopeRef, ...]) -> bool:
    """Whether a caller at ``selected_path`` (empty: no selection) reads a definition owned by ``owner``."""
    return owner is None or owner in selected_path


def owner_is_manageable(owner: ScopeRef | None, selected_path: tuple[ScopeRef, ...]) -> bool:
    """Whether a caller at ``selected_path`` (empty: no selection) manages a definition owned by ``owner``."""
    if owner is None:
        return len(selected_path) <= 1
    return bool(selected_path) and owner == selected_path[-1]


def catalog_owner_path(selected_path: tuple[ScopeRef, ...]) -> tuple[ScopeRef, ...]:
    """The scope path that owns a definition created under ``selected_path``; empty for a tenant-wide definition.

    The directory root is the tenant catalog, so only a selection below it creates a privately owned definition,
    owned by its leaf.
    """
    return selected_path if len(selected_path) > 1 else ()
