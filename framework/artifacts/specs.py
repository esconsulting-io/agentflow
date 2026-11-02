"""
`@artifact` decorator — filesystem-discovered registration analog of
`@prompt_block` / `SKILL.md` for artifact types.

Each `artifacts/<type>/ARTIFACT.py` file defines one `@artifact`-decorated
summarizer function. The decorator:

  - **Level-1 summary** (``ArtifactDefault.description``) is a required 1–2
    sentence blurb — what the artifact is and when to use it. Only this is
    injected into every request's ``available_artifacts`` system block,
    mirroring how ``available_skills`` injects only name + description.
  - **Level-2 teaching prompt** (``ArtifactDefault.body``) carries the full
    tag contract. It comes from a sibling ``PROMPT.md`` if present, otherwise
    from the decorated function's docstring, and is loaded on demand via the
    ``load_artifact_spec`` tool rather than injected into the cached prefix.
    File-based prompts are recommended for anything longer than a line or
    two — editors give them syntax highlighting and avoid the Python
    indent-hygiene dance.
  - **function body** becomes the summarizer, registered into
    ``_SUMMARIZERS`` under the same name as the type.
  - **kwargs** carry the metadata (label, icon, actions, status labels, etc.)
    that the bootstrap upserts into the tenant ``artifacts`` table.

Registering a type via ``@artifact`` also adds its name to ``_STRICT_TYPES``
so a missing-summarizer lookup raises instead of silently falling back to
passthrough — matching the fail-loud behavior skills picked up in #288.

Framework-shipped types each live in ``artifacts/<type>/ARTIFACT.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import inspect
from pathlib import Path
import re
from typing import TYPE_CHECKING

from pydantic import ValidationError
from pydantic_core import ErrorDetails

from config.settings import MAIN_AGENT_NAME
from framework.artifacts.action_specs import (
    ActionSpec,
    ArtifactToolActionConfig,
    ContentEditAction,
    EventAction,
    StateAction,
    ToolAction,
)
from framework.artifacts.defaults import (
    ArtifactAutoOpen,
    ArtifactBackendActionRoute,
    ArtifactCacheRefNormalizer,
    ArtifactContentPreparer,
    ArtifactDefault,
    ArtifactExportFormat,
    ProgressPhrase,
    normalize_progress_phrases,
    register_default,
)
from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS, Summarizer
from framework.artifacts.type_names import ARTIFACT_TYPE_MAX_LENGTH, ARTIFACT_TYPE_PATTERN

if TYPE_CHECKING:
    from pydantic import BaseModel

_ACTION_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")
_POLICY_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# An authored type's teaching body is its tag contract, read whole before the
# first tag (``load_artifact_spec``), so it is capped where it is produced
# rather than paged where it is read. The largest bundled spec is ~4k chars.
MAX_ARTIFACT_SPEC_BODY_CHARS = 32_000
_AUTO_OPEN_VALUES = {"never", "on_start", "on_progress", "on_output", "on_complete"}
_DISPLAY_MODE_VALUES = {"panel", "inline"}

# In-memory registries populated at import time by ``@artifact``. These are
# the source of truth for the per-event contract (event action names + their
# summary schemas + follow-up behavior) and for the content schema of the artifact's ``content``
# dict. None of this is persisted to the per-tenant ``artifacts`` table —
# the contract is code-owned, not tenant-configurable.
_EVENT_ACTIONS: dict[str, frozenset[str]] = {}
_EVENT_SCHEMAS: dict[str, dict[str, type[BaseModel]]] = {}
_EVENT_FOLLOW_UP_ACTIONS: dict[str, frozenset[str]] = {}
_CONTENT_SCHEMAS: dict[str, type[BaseModel]] = {}
_STATE_SCHEMAS: dict[str, type[BaseModel]] = {}
_CONTENT_EDIT_ACTIONS: dict[str, ContentEditAction] = {}
_TOOL_ACTIONS: dict[tuple[str, str], ArtifactToolActionConfig] = {}


class ArtifactStateValidationError(ValueError):
    """Raised when artifact runtime state does not match its declared schema."""

    def __init__(self, type_name: str, errors: list[ErrorDetails]) -> None:
        self.type_name = type_name
        self.errors = errors
        super().__init__(f"State for artifact type '{type_name}' does not match its declared schema.")


class ArtifactContentValidationError(ValueError):
    """Raised when artifact content does not match its declared schema."""

    def __init__(self, type_name: str, errors: list[ErrorDetails]) -> None:
        self.type_name = type_name
        self.errors = errors
        super().__init__(f"Content for artifact type '{type_name}' does not match its declared schema.")

    @property
    def feedback(self) -> str:
        """Bounded field-level feedback for the authoring agent or an explicit edit failure."""
        return "\n".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in self.errors[:8])


def get_event_actions(type_name: str) -> frozenset[str]:
    """Event-only action names for a given artifact type (empty if none)."""
    return _EVENT_ACTIONS.get(type_name, frozenset())


def get_event_schema(type_name: str, action_name: str) -> type[BaseModel] | None:
    """Summary schema for a ``(type, event_action)`` pair, if one was declared."""
    return _EVENT_SCHEMAS.get(type_name, {}).get(action_name)


def get_event_action_triggers_follow_up(type_name: str, action_name: str) -> bool:
    """Whether a declared event action should prompt an immediate follow-up."""
    return action_name in _EVENT_FOLLOW_UP_ACTIONS.get(type_name, frozenset())


def get_content_schema(type_name: str) -> type[BaseModel] | None:
    """Pydantic model describing the artifact's ``content`` dict, if declared."""
    return _CONTENT_SCHEMAS.get(type_name)


def get_state_schema(type_name: str) -> type[BaseModel] | None:
    """Pydantic model describing the artifact's runtime ``state`` dict, if declared."""
    return _STATE_SCHEMAS.get(type_name)


def get_content_edit_action(type_name: str) -> ContentEditAction | None:
    """Return the content-edit promotion contract for an artifact type."""
    return _CONTENT_EDIT_ACTIONS.get(type_name)


def get_artifact_tool_action_config(
    artifact_type: str,
    action_name: str,
) -> ArtifactToolActionConfig | None:
    """Return the declared tool execution contract for an artifact action."""
    return _TOOL_ACTIONS.get((artifact_type, action_name))


def artifact_tool_action_configs_for_type(artifact_type: str) -> tuple[ArtifactToolActionConfig, ...]:
    """Return every tool-backed action declared for one artifact type."""
    return tuple(
        config for (configured_type, _action_name), config in _TOOL_ACTIONS.items() if configured_type == artifact_type
    )


def artifact_tool_action_config_for_completed_state(
    artifact_type: str,
    completed_state: str,
) -> ArtifactToolActionConfig | None:
    """Resolve the tool action whose successful transition owns a state key."""
    matches = [
        config
        for config in artifact_tool_action_configs_for_type(artifact_type)
        if config.completed_state == completed_state
    ]
    if len(matches) > 1:
        raise ValueError(
            f"Artifact type {artifact_type!r} declares multiple tool actions for completed state {completed_state!r}"
        )
    return matches[0] if matches else None


def artifact_tool_action_managed_state_keys(artifact_type: str) -> frozenset[str]:
    """Return state keys reserved by tool-backed actions for one artifact type."""
    keys: set[str] = set()
    for config in artifact_tool_action_configs_for_type(artifact_type):
        keys.update(config.managed_state_keys)
    return frozenset(keys)


def is_tool_backed_artifact_type(artifact_type: str) -> bool:
    """Whether any backend action on this artifact type executes a tool."""
    return bool(artifact_tool_action_configs_for_type(artifact_type))


def normalize_artifact_state(type_name: str, state: dict) -> dict:
    """Validate and normalize an artifact state dict through its declared schema.

    Unknown artifact types, or types without a state schema, pass through unchanged.
    Schema-owning artifacts get one place to define defaults, accepted literals,
    aliases, and legacy-field compatibility.
    """
    schema = get_state_schema(type_name)
    if schema is None:
        return state
    try:
        return schema.model_validate(state).model_dump(mode="json")
    except ValidationError as exc:
        raise ArtifactStateValidationError(type_name, exc.errors()) from exc


PREVIOUS_CONTENT_CONTEXT_KEY = "previous_content"


def normalize_artifact_content(type_name: str, content: dict, *, previous: dict | None = None) -> dict:
    """Validate and normalize artifact content through its declared schema.

    Unknown artifact types, or types without a content schema, pass through unchanged.
    This mirrors ``normalize_artifact_state`` so persistence paths can enforce
    the contracts that manifests already publish.

    ``previous`` is the saved content this content replaces (``None`` for new content). Schemas
    read it from the validation context under ``PREVIOUS_CONTENT_CONTEXT_KEY`` so parts a save
    leaves unchanged keep the contract they were saved under.
    """
    schema = get_content_schema(type_name)
    if schema is None:
        return content
    try:
        return schema.model_validate(content, context={PREVIOUS_CONTENT_CONTEXT_KEY: previous}).model_dump(mode="json")
    except ValidationError as exc:
        raise ArtifactContentValidationError(type_name, exc.errors()) from exc


def get_all_schemas() -> dict[str, dict]:
    """Aggregate all registered schemas as JSON Schema for the ``/schemas`` endpoint.

    Shape::

        {
          "<type>": {
            "content": <json_schema>?,
            "events": {"<action_name>": <json_schema>, ...}?,
          },
          ...
        }

    Types with neither a content nor event schema are omitted so the endpoint
    payload stays small.
    """
    result: dict[str, dict] = {}
    for type_name, content_schema in _CONTENT_SCHEMAS.items():
        result.setdefault(type_name, {})["content"] = content_schema.model_json_schema()
    for type_name, state_schema in _STATE_SCHEMAS.items():
        result.setdefault(type_name, {})["state"] = state_schema.model_json_schema()
    for type_name, events in _EVENT_SCHEMAS.items():
        result.setdefault(type_name, {})["events"] = {
            name: schema.model_json_schema() for name, schema in events.items()
        }
    return result


def artifact(
    *,
    artifact_type: str | None = None,
    type: str | None = None,
    label: str,
    icon: str = "sparkles",
    default_status: str = "Draft",
    in_progress_status: str = "",
    actions: dict[str, ActionSpec] | None = None,
    requires_review: bool = False,
    review_resolves_on: Sequence[str] = (),
    content_schema: type[BaseModel] | None = None,
    state_schema: type[BaseModel] | None = None,
    content_edit_action: ContentEditAction | None = None,
    supports_streaming: bool = True,
    display_mode: str = "panel",
    auto_open: ArtifactAutoOpen = "on_complete",
    stream_progress: bool = False,
    stream_result: bool = True,
    progress_updates: Sequence[ProgressPhrase | tuple[str, str] | dict[str, str]] = (),
    progress_update_interval_bytes: int = 1600,
    backend_actions: Sequence[str] = (),
    backend_action_routes: Mapping[str, ArtifactBackendActionRoute] | None = None,
    tool_actions: dict[str, ToolAction] | None = None,
    server_managed_state_keys: Sequence[str] = (),
    server_managed_content_keys: Sequence[str] = (),
    derived_content_keys: Sequence[str] = (),
    content_preparer: ArtifactContentPreparer | None = None,
    llm_authored: bool = True,
    export_formats: Sequence[ArtifactExportFormat] = (),
    default_export_format: ArtifactExportFormat | None = None,
    new_agent_order: int | None = None,
    required_tools: Sequence[str] = (),
    required_skills: Sequence[str] = (),
    cache_ref_normalizer: ArtifactCacheRefNormalizer | None = None,
    cache_ref_sources: Sequence[str] = (),
    content_attributes: Sequence[str] = (),
    description: str,
    agent: str | list[str] | None = None,
) -> Callable[[Summarizer], Summarizer]:
    """Register an artifact type: metadata + teaching prompt + summarizer.

    The decorated function:
      - Its body summarizes artifact content into a compact preview dict.
      - Its teaching prompt — the Level-2 full tag contract loaded on demand
        via ``load_artifact_spec`` — comes from a sibling ``PROMPT.md`` in the
        same folder as the ARTIFACT.py if present, otherwise from the
        decorated function's docstring.

    ``description`` is the required Level-1 catalog summary: a 1–2 sentence
    statement of what the artifact is and when to emit it, and the only
    artifact text injected into every request via ``available_artifacts``.

    ``actions`` maps action names to their spec:
      - ``StateAction(timestamp_key=...)`` fires on ``PATCH /state``
        falsy→truthy transitions (single slot per artifact/action).
      - ``EventAction(summary_schema=..., triggers_follow_up=True)`` fires
        per-event via ``POST /artifacts/{id}/action`` (one slot per
        ``event_id``), optionally asking the backend to start a follow-up agent
        message after the action is recorded.
    The two kinds coexist in one dict; mix freely.

    ``requires_review`` marks per-conversation artifact instances that should
    project an active ``needs_review`` conversation marker until one of the
    action names in ``review_resolves_on`` is recorded.

    ``content_schema`` optionally declares a Pydantic model describing the
    artifact's ``content`` dict. When set, the schema is published via the
    ``/artifacts/schemas`` endpoint so frontends can generate types or
    runtime guards, and backends can validate content before calling the
    summarizer.

    Parameters mirror ``ArtifactDefault`` minus ``name`` (taken from ``type``),
    ``body`` (resolved from PROMPT.md or docstring), and ``summarizer_name``
    (always equal to ``type`` so the dict lookup is stable).
    ``content_schema`` and each ``EventAction.summary_schema`` are in-memory
    only (not persisted) because their contract is code-owned, not
    tenant-configurable.

    ``state_schema`` is the same code-owned contract for an artifact instance's
    runtime state. It gives action endpoints and generic ``PATCH /state`` callers
    a typed, testable transition surface instead of ad hoc dict keys.

    ``backend_actions`` names actions handled by specialized backend routes
    rather than the generic state/event endpoints. They appear in generated
    manifests so dev docs reflect the complete action surface.
    ``backend_action_routes`` owns the corresponding client-facing HTTP route
    metadata; every backend action must declare exactly one route.

    ``tool_actions`` declares which backend actions execute tools after an
    authenticated user reviews and confirms the artifact. The declared tools
    are independent of agent assignments. Their normal runtime policy remains
    active, except the artifact review itself is the approval ceremony for that
    exact action invocation.

    ``stream_progress`` and ``progress_updates`` declare artifact-generation
    progress emitted as ``ArtifactProgress`` live deltas. ``stream_result``
    declares whether partial artifact content should continue to be persisted
    during XML streaming. After an agent presents an artifact marker,
    ``auto_open`` tells the frontend when its registered renderer may open;
    it does not present tool output by itself.

    ``server_managed_state_keys`` and ``server_managed_content_keys`` reserve
    artifact-specific fields from user edits. ``llm_authored=False`` keeps
    backend-produced artifacts out of model-authored catalogs.

    ``export_formats`` and ``default_export_format`` declare the formats the
    core attachment materializer supports for this artifact. ``new_agent_order``
    opts the type into the ordered default selection for newly created agents.
    ``cache_ref_normalizer`` optionally converts a cached tool result into the
    artifact's canonical content shape before a ``ref=\"cr_...\"`` tag is expanded.
    It must be synchronous and perform no I/O.

    ``cache_ref_sources`` names the cached tools whose results this type
    displays: a ``ref="cr_..."`` tag of this type expands only a cache entry one
    of these tools produced, wherever that tool registers its summarizer.

    ``content_attributes`` declares XML attributes that belong in the parsed
    artifact content. Undeclared attributes remain transport metadata.
    """
    type_name = artifact_type or type
    if artifact_type and type and artifact_type != type:
        raise ValueError(
            f"@artifact received conflicting artifact_type={artifact_type!r} and type={type!r}; "
            "provide only artifact_type."
        )
    if not type_name or not ARTIFACT_TYPE_PATTERN.fullmatch(type_name):
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) must be lowercase alphanumeric with underscores "
            f"(pattern: {ARTIFACT_TYPE_PATTERN.pattern}); the type doubles as the LLM-emitted XML tag name."
        )
    if len(type_name) > ARTIFACT_TYPE_MAX_LENGTH:
        raise ValueError(f"@artifact(artifact_type={type_name!r}) exceeds {ARTIFACT_TYPE_MAX_LENGTH} chars.")
    if not label:
        raise ValueError(f"@artifact(artifact_type={type_name!r}) requires a non-empty label.")
    if not description or not description.strip():
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) requires a non-empty description — the 1–2 sentence "
            "Level-1 catalog summary (what the artifact is and when to use it) surfaced in "
            "<available_artifacts>. The full tag contract lives in the teaching body loaded on demand via "
            "load_artifact_spec."
        )
    if auto_open not in _AUTO_OPEN_VALUES:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) auto_open must be one of {sorted(_AUTO_OPEN_VALUES)!r}."
        )
    if display_mode not in _DISPLAY_MODE_VALUES:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) display_mode must be one of {sorted(_DISPLAY_MODE_VALUES)!r}."
        )
    if progress_update_interval_bytes <= 0:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) progress_update_interval_bytes must be greater than zero."
        )
    if content_edit_action is not None and not _ACTION_NAME_PATTERN.match(content_edit_action.action_name):
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) content_edit_action.action_name must match "
            f"{_ACTION_NAME_PATTERN.pattern}."
        )

    # Split the unified ``actions`` dict into the two concrete trigger modes.
    # State actions land in ``ArtifactDefault.actions`` (the DB-persisted
    # flat dict the state-diff path reads). Event actions land in the
    # in-memory registries; the ``/action`` endpoint consults both paths.
    state_actions: dict[str, str | None] = {}
    event_action_names: set[str] = set()
    event_schemas: dict[str, type[BaseModel]] = {}
    event_follow_up_actions: set[str] = set()
    for action_name, spec in (actions or {}).items():
        if not _ACTION_NAME_PATTERN.match(action_name):
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) actions[{action_name!r}] must match "
                f"{_ACTION_NAME_PATTERN.pattern}."
            )
        if isinstance(spec, StateAction):
            state_actions[action_name] = spec.timestamp_key
        elif isinstance(spec, EventAction):
            event_action_names.add(action_name)
            if spec.summary_schema is not None:
                event_schemas[action_name] = spec.summary_schema
            if spec.triggers_follow_up:
                event_follow_up_actions.add(action_name)
        else:
            raise TypeError(
                f"@artifact(artifact_type={type_name!r}) actions[{action_name!r}] must be StateAction(...) or "
                f"EventAction(...); got {spec.__class__.__name__}."
            )
    review_action_names = tuple(review_resolves_on)
    if requires_review and not review_action_names:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) requires_review=True requires at least one "
            "review_resolves_on action."
        )
    known_action_names = set(state_actions) | event_action_names
    for action_name in review_action_names:
        if not _ACTION_NAME_PATTERN.match(action_name):
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) review_resolves_on entry {action_name!r} must match "
                f"{_ACTION_NAME_PATTERN.pattern}."
            )
        if action_name not in known_action_names:
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) review_resolves_on entry {action_name!r} must also be "
                "declared in actions."
            )

    default_agents = _validate_default_agents(type_name, agent)
    dependencies = {}
    for field_name, names in (
        ("required_tools", required_tools),
        ("required_skills", required_skills),
    ):
        if isinstance(names, str) or not isinstance(names, Sequence):
            raise TypeError(f"@artifact {field_name} must be a sequence of exact resource names")
        if any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name) for name in names):
            raise ValueError(f"@artifact {field_name} contains an invalid resource name")
        if len(names) != len(set(names)):
            raise ValueError(f"@artifact {field_name} cannot contain duplicates")
        dependencies[field_name] = tuple(names)
    normalized_progress_updates = normalize_progress_phrases(
        progress_updates, owner_label=f"@artifact(artifact_type={type_name!r})"
    )
    validated_backend_actions = tuple(
        _validate_action_name(type_name, action, field_name="backend_actions") for action in backend_actions
    )
    if len(validated_backend_actions) != len(set(validated_backend_actions)):
        raise ValueError(f"@artifact(artifact_type={type_name!r}) backend_actions cannot contain duplicates.")
    validated_backend_action_routes = _validate_backend_action_routes(
        type_name,
        validated_backend_actions,
        backend_action_routes,
    )
    validated_managed_state_keys = _validate_policy_keys(
        type_name,
        server_managed_state_keys,
        field_name="server_managed_state_keys",
    )
    validated_managed_content_keys = _validate_policy_keys(
        type_name,
        server_managed_content_keys,
        field_name="server_managed_content_keys",
    )
    validated_derived_content_keys = _validate_policy_keys(
        type_name, derived_content_keys, field_name="derived_content_keys"
    )
    if content_preparer is not None and not inspect.iscoroutinefunction(content_preparer):
        raise TypeError("Artifact content_preparer must be an async function.")
    if validated_derived_content_keys and (content_preparer is None or supports_streaming):
        raise ValueError("Derived artifact content requires a content_preparer and supports_streaming=False.")
    if validated_derived_content_keys & validated_managed_content_keys:
        raise ValueError("Derived and immutable artifact content keys must be disjoint.")
    if validated_derived_content_keys:
        if content_schema is None:
            raise ValueError("Derived artifact content requires a content_schema.")
        if any(
            key not in content_schema.model_fields or content_schema.model_fields[key].is_required()
            for key in validated_derived_content_keys
        ):
            raise ValueError("Derived content fields must be declared in content_schema with defaults.")
    validated_content_attributes = _validate_policy_keys(
        type_name,
        content_attributes,
        field_name="content_attributes",
    )
    if not isinstance(llm_authored, bool):
        raise TypeError(f"@artifact(artifact_type={type_name!r}) llm_authored must be bool.")
    validated_export_formats = _validate_export_formats(type_name, export_formats, default_export_format)
    if new_agent_order is not None and (
        isinstance(new_agent_order, bool) or not isinstance(new_agent_order, int) or new_agent_order < 0
    ):
        raise ValueError(f"@artifact(artifact_type={type_name!r}) new_agent_order must be a non-negative integer.")
    if cache_ref_normalizer is not None and not callable(cache_ref_normalizer):
        raise TypeError(f"@artifact(artifact_type={type_name!r}) cache_ref_normalizer must be callable.")
    if cache_ref_normalizer is not None and inspect.iscoroutinefunction(cache_ref_normalizer):
        raise TypeError(f"@artifact(artifact_type={type_name!r}) cache_ref_normalizer must be synchronous.")
    if isinstance(cache_ref_sources, str) or not all(
        isinstance(source, str) and source for source in cache_ref_sources
    ):
        raise TypeError(f"@artifact(artifact_type={type_name!r}) cache_ref_sources must be a sequence of tool names.")
    validated_tool_actions: dict[str, ArtifactToolActionConfig] = {}
    managed_state_owners: dict[str, str] = {}
    for action_name, tool_action in (tool_actions or {}).items():
        validated_action_name = _validate_action_name(type_name, action_name, field_name="tool_actions")
        if validated_action_name not in validated_backend_actions:
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}] must also be declared in "
                "backend_actions."
            )
        if not isinstance(tool_action, ToolAction):
            raise TypeError(
                f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}] must be ToolAction(...); "
                f"got {tool_action.__class__.__name__}."
            )
        if not tool_action.tool_names:
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}].tool_names cannot be empty."
            )
        validated_tool_names: list[str] = []
        for tool_name in tool_action.tool_names:
            if (
                not isinstance(tool_name, str)
                or not _ACTION_NAME_PATTERN.match(tool_name)
                or tool_name != tool_name.strip()
            ):
                raise ValueError(
                    f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}] contains invalid "
                    f"tool name {tool_name!r}."
                )
            if tool_name in validated_tool_names:
                raise ValueError(
                    f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}] contains duplicate "
                    f"tool name {tool_name!r}."
                )
            validated_tool_names.append(tool_name)
        state_names = {
            "completed_state": tool_action.completed_state,
            "in_progress_state": tool_action.in_progress_state,
            "discarded_state": tool_action.discarded_state,
        }
        for field_name, state_name in state_names.items():
            if state_name is None and field_name == "discarded_state":
                continue
            _validate_action_name(
                type_name,
                state_name,
                field_name=f"tool_actions[{action_name!r}].{field_name}",
            )
        if (
            isinstance(tool_action.lease_timeout_seconds, bool)
            or not isinstance(tool_action.lease_timeout_seconds, int)
            or tool_action.lease_timeout_seconds <= 0
        ):
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) "
                f"tool_actions[{action_name!r}].lease_timeout_seconds must be a positive integer."
            )
        if tool_action.completed_state not in state_actions:
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}].completed_state must also "
                "be declared as a StateAction."
            )
        if tool_action.discarded_state is not None and tool_action.discarded_state not in state_actions:
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}].discarded_state must also "
                "be declared as a StateAction."
            )
        config = ArtifactToolActionConfig(
            artifact_type=type_name,
            action_name=action_name,
            tool_names=tuple(validated_tool_names),
            completed_state=tool_action.completed_state,
            in_progress_state=tool_action.in_progress_state,
            discarded_state=tool_action.discarded_state,
            lease_timeout_seconds=tool_action.lease_timeout_seconds,
        )
        local_state_owners: dict[str, str] = {}
        for field_name, state_key in config.managed_state_fields:
            existing_field = local_state_owners.get(state_key)
            if existing_field is not None:
                raise ValueError(
                    f"@artifact(artifact_type={type_name!r}) tool_actions[{action_name!r}] derives state key "
                    f"{state_key!r} from both {existing_field} and {field_name}."
                )
            local_state_owners[state_key] = field_name
        for state_key in config.managed_state_keys:
            existing_owner = managed_state_owners.get(state_key)
            if existing_owner is not None:
                raise ValueError(
                    f"@artifact(artifact_type={type_name!r}) tool actions {existing_owner!r} and "
                    f"{action_name!r} both manage state key {state_key!r}."
                )
            managed_state_owners[state_key] = action_name
        validated_tool_actions[action_name] = config
    if validated_tool_actions and content_schema is None:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) tool_actions requires a content_schema so reviewed "
            "snapshots have an exact contract."
        )

    def decorator(fn: Summarizer) -> Summarizer:
        existing = _SUMMARIZERS.get(type_name)
        if existing is not None and existing is not fn:
            raise ValueError(
                f"Duplicate @artifact registration for type {type_name!r}: a different summarizer "
                "is already registered. Rename the type or remove the conflicting registration."
            )
        teaching = _resolve_teaching_body(fn)
        body_problem = artifact_spec_body_problem(teaching) if llm_authored else None
        if body_problem is not None:
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) teaching body {body_problem}. An authored type needs its "
                "tag contract in a sibling PROMPT.md or the summarizer's docstring; load_artifact_spec serves it "
                "whole."
            )
        _SUMMARIZERS[type_name] = fn
        _STRICT_TYPES.add(type_name)
        if event_action_names:
            _EVENT_ACTIONS[type_name] = frozenset(event_action_names)
        if event_schemas:
            _EVENT_SCHEMAS[type_name] = dict(event_schemas)
        if event_follow_up_actions:
            _EVENT_FOLLOW_UP_ACTIONS[type_name] = frozenset(event_follow_up_actions)
        if content_schema is not None:
            _CONTENT_SCHEMAS[type_name] = content_schema
        if state_schema is not None:
            _STATE_SCHEMAS[type_name] = state_schema
        if content_edit_action is not None:
            _CONTENT_EDIT_ACTIONS[type_name] = content_edit_action
        for key in tuple(_TOOL_ACTIONS):
            if key[0] == type_name and key[1] not in validated_tool_actions:
                _TOOL_ACTIONS.pop(key)
        for action_name, tool_action_config in validated_tool_actions.items():
            existing_tool_action = _TOOL_ACTIONS.get((type_name, action_name))
            if existing_tool_action is not None and existing_tool_action != tool_action_config:
                raise ValueError(
                    f"Duplicate tool action registration for {type_name}.{action_name} with a different contract."
                )
            _TOOL_ACTIONS[(type_name, action_name)] = tool_action_config
        register_default(
            ArtifactDefault(
                name=type_name,
                description=description,
                body=teaching,
                label=label,
                icon=icon,
                default_status=default_status,
                in_progress_status=in_progress_status,
                actions=state_actions,
                requires_review=requires_review,
                review_resolves_on=review_action_names,
                supports_streaming=supports_streaming,
                display_mode=display_mode,
                auto_open=auto_open,
                stream_progress=stream_progress,
                stream_result=stream_result,
                progress_updates=normalized_progress_updates,
                progress_update_interval_bytes=progress_update_interval_bytes,
                summarizer_name=type_name,
                default_agents=default_agents,
                backend_actions=validated_backend_actions,
                backend_action_routes=validated_backend_action_routes,
                server_managed_state_keys=validated_managed_state_keys,
                server_managed_content_keys=validated_managed_content_keys,
                derived_content_keys=validated_derived_content_keys,
                content_preparer=content_preparer,
                llm_authored=llm_authored,
                export_formats=validated_export_formats,
                default_export_format=default_export_format,
                new_agent_order=new_agent_order,
                required_tools=dependencies["required_tools"],
                required_skills=dependencies["required_skills"],
                cache_ref_normalizer=cache_ref_normalizer,
                cache_ref_sources=frozenset(cache_ref_sources),
                content_attributes=validated_content_attributes,
            )
        )
        return fn

    return decorator


def _validate_action_name(type_name: str, action_name: str, *, field_name: str) -> str:
    if not isinstance(action_name, str) or not _ACTION_NAME_PATTERN.match(action_name):
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) {field_name} entry {action_name!r} must match "
            f"{_ACTION_NAME_PATTERN.pattern}."
        )
    return action_name


def _validate_backend_action_routes(
    type_name: str,
    backend_actions: tuple[str, ...],
    routes: Mapping[str, ArtifactBackendActionRoute] | None,
) -> dict[str, ArtifactBackendActionRoute]:
    if routes is None:
        routes = {}
    if not isinstance(routes, Mapping):
        raise TypeError(f"@artifact(artifact_type={type_name!r}) backend_action_routes must be a mapping.")
    action_names = set(backend_actions)
    route_names = set(routes)
    if route_names != action_names:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) backend_action_routes must exactly match backend_actions; "
            f"missing={sorted(action_names - route_names)}, unknown={sorted(route_names - action_names)}."
        )
    validated: dict[str, ArtifactBackendActionRoute] = {}
    for action_name, route in routes.items():
        _validate_action_name(type_name, action_name, field_name="backend_action_routes")
        if not isinstance(route, ArtifactBackendActionRoute):
            raise TypeError(
                f"@artifact(artifact_type={type_name!r}) backend_action_routes[{action_name!r}] must be "
                "ArtifactBackendActionRoute(...)."
            )
        validated[action_name] = route
    return validated


def _validate_policy_keys(type_name: str, keys: Sequence[str], *, field_name: str) -> frozenset[str]:
    if isinstance(keys, str):
        raise TypeError(f"@artifact(artifact_type={type_name!r}) {field_name} must be a sequence of field names.")
    values = tuple(keys)
    if len(values) != len(set(values)):
        raise ValueError(f"@artifact(artifact_type={type_name!r}) {field_name} cannot contain duplicates.")
    for key in values:
        if not isinstance(key, str) or not _POLICY_KEY_PATTERN.fullmatch(key):
            raise ValueError(
                f"@artifact(artifact_type={type_name!r}) {field_name} entry {key!r} must match "
                f"{_POLICY_KEY_PATTERN.pattern}."
            )
    return frozenset(values)


def _validate_export_formats(
    type_name: str,
    formats: Sequence[ArtifactExportFormat],
    default_format: ArtifactExportFormat | None,
) -> frozenset[ArtifactExportFormat]:
    supported = {"csv", "docx", "html", "mp3", "pdf", "xlsx"}
    if isinstance(formats, str):
        raise TypeError(f"@artifact(artifact_type={type_name!r}) export_formats must be a sequence of formats.")
    values = tuple(formats)
    if len(values) != len(set(values)):
        raise ValueError(f"@artifact(artifact_type={type_name!r}) export_formats cannot contain duplicates.")
    invalid = sorted(format for format in values if format not in supported)
    if invalid:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) export_formats contains unsupported formats: {invalid}."
        )
    if default_format is not None and default_format not in values:
        raise ValueError(
            f"@artifact(artifact_type={type_name!r}) default_export_format must be declared in export_formats."
        )
    return frozenset(values)


def _validate_default_agents(type_name: str, agent: str | list[str] | None) -> list[str]:
    if agent is None:
        return [MAIN_AGENT_NAME]
    if isinstance(agent, str):
        if not agent or agent != agent.strip():
            raise ValueError(f"@artifact(artifact_type={type_name!r}) agent must be a non-empty canonical agent name.")
        default_agents = [agent]
    elif isinstance(agent, list):
        default_agents = []
        seen: set[str] = set()
        for index, name in enumerate(agent):
            if not isinstance(name, str):
                raise TypeError(
                    f"@artifact(artifact_type={type_name!r}) agent[{index}] must be str; got {type(name).__name__}."
                )
            if not name or name != name.strip():
                raise ValueError(
                    f"@artifact(artifact_type={type_name!r}) agent[{index}] must be a non-empty canonical agent name."
                )
            if name in seen:
                raise ValueError(
                    f"@artifact(artifact_type={type_name!r}) agent entries must be unique; duplicate {name!r}."
                )
            seen.add(name)
            default_agents.append(name)
    else:
        raise TypeError(f"@artifact(artifact_type={type_name!r}) agent must be str | list[str] | None.")

    return default_agents


def artifact_spec_body_problem(body: str) -> str | None:
    """Why an authored artifact type's teaching body cannot be served whole, or ``None`` when it can."""
    if not body.strip():
        return "is empty"
    if len(body) > MAX_ARTIFACT_SPEC_BODY_CHARS:
        return f"is {len(body):,} characters; the limit is {MAX_ARTIFACT_SPEC_BODY_CHARS:,}"
    return None


def _resolve_teaching_body(fn: Summarizer) -> str:
    """Return the teaching body for an ``@artifact`` function.

    A sibling ``PROMPT.md`` in the same folder as the ARTIFACT.py wins when
    present — easier to author than a Python docstring for content that
    includes XML tags, backticks, and multi-paragraph guidance. Fallback is
    the decorated function's docstring (``inspect.cleandoc`` strips the
    common indent left by the source layout).

    Returns an empty string when neither is available, which registration
    rejects for an authored (``llm_authored``) type.
    """
    prompt_path = _sibling_prompt_md(fn)
    if prompt_path is not None:
        return prompt_path.read_text(encoding="utf-8").strip()
    return inspect.cleandoc(fn.__doc__ or "")


def _sibling_prompt_md(fn: Summarizer) -> Path | None:
    """Return ``<artifact-folder>/PROMPT.md`` if it exists, else ``None``.

    ``inspect.getfile`` can raise ``TypeError`` for builtins / lambdas /
    dynamically-generated callables — the fallback to docstring handles
    those cases.
    """
    try:
        source_file = inspect.getfile(fn)
    except TypeError:
        return None
    candidate = Path(source_file).parent / "PROMPT.md"
    return candidate if candidate.is_file() else None


__all__ = [
    "MAX_ARTIFACT_SPEC_BODY_CHARS",
    "ArtifactContentValidationError",
    "ArtifactStateValidationError",
    "artifact",
    "artifact_spec_body_problem",
    "artifact_tool_action_config_for_completed_state",
    "artifact_tool_action_configs_for_type",
    "artifact_tool_action_managed_state_keys",
    "get_all_schemas",
    "get_artifact_tool_action_config",
    "get_content_edit_action",
    "get_content_schema",
    "get_event_action_triggers_follow_up",
    "get_event_actions",
    "get_event_schema",
    "get_state_schema",
    "is_tool_backed_artifact_type",
    "PREVIOUS_CONTENT_CONTEXT_KEY",
    "normalize_artifact_content",
    "normalize_artifact_state",
]
