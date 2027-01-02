"""``@artifact``: code-owned registration of an artifact type.

Each ``artifacts/<type>/ARTIFACT.py`` defines one ``@artifact``-decorated summarizer function:

- ``description`` (``ArtifactDefault.description``) is the required 1-2 sentence catalog summary: what the
  artifact is and when to use it. Only this text is injected into every request's ``<available_artifacts>`` block.
- The teaching body (``ArtifactDefault.body``) carries the full tag contract. It comes from exactly one of the
  ``spec=`` argument (text built from the constants the code enforces), a sibling ``PROMPT.md``, or the decorated
  function's docstring, and ``load_artifact_spec`` serves it on demand.
- The function itself is the summarizer, registered in ``_SUMMARIZERS`` under the type name. Registration also adds
  the name to ``_STRICT_TYPES`` so a missing summarizer lookup raises.
- The keyword arguments carry the metadata (label, icon, actions, status labels, ...) that bootstrap upserts into
  the tenant ``artifacts`` table, plus code-owned contracts (content/state schemas, event and tool actions) held
  in the in-memory registries below.

``@artifact`` arguments
-----------------------

The decorated function:
  - Its body summarizes artifact content into a compact preview dict with a
    non-empty ``title``, facts about the content, and a short verbatim
    ``preview`` excerpt when the artifact has previewable content.
  - Its teaching prompt — the Level-2 full tag contract loaded on demand
    via ``load_artifact_spec`` — comes from ``spec`` when given, else from a
    sibling ``PROMPT.md`` in the same folder as the ARTIFACT.py, else from
    the decorated function's docstring.

``spec`` is the teaching body as text built in code, for types whose
contract is enforced by code constants: the model then reads exactly the
limits and rule sets the validator applies. A type that passes ``spec``
may not also have a ``PROMPT.md`` or a summarizer docstring.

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
artifact's ``content`` dict. When set, persistence validates content
through it (``normalize_artifact_content``) and the generated artifact
manifests publish its JSON schema.

The required ``name`` is the definition identifier. Other metadata mirrors
``ArtifactDefault`` except ``body`` (``spec``, PROMPT.md or docstring)
and ``summarizer_name`` (derived from ``name`` for a stable dict lookup).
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
inline artifacts never open a panel. Panels open on completion by default.
Use on_output for a usable draft before completion, or never for manual opening.

``server_managed_state_keys`` and ``server_managed_content_keys`` reserve
artifact-specific fields from user edits. ``llm_authored=False`` keeps
backend-produced artifacts out of model-authored catalogs.

``export_formats`` and ``default_export_format`` declare the formats the
core attachment materializer supports for this artifact.
``cache_ref_normalizer`` optionally converts a cached tool result into the
artifact's canonical content shape before a ``ref=\"cr_...\"`` tag is expanded.
It must be synchronous and perform no I/O.

``cache_ref_sources`` names the cached tools whose results this type
displays: a ``ref="cr_..."`` tag of this type expands only a cache entry one
of these tools produced, wherever that tool registers its summarizer.

``content_attributes`` declares XML attributes that belong in the parsed
artifact content. Undeclared attributes remain transport metadata.

Shared content behaviour is declared as data and implemented once:

- ``accepts_attachments`` makes the authored ``attachments`` field a list of
  message attachments: entries are validated, ``{"art_id": ...}`` entries
  are materialized into files, and conversation uploads named by an entry
  supply its ``file_id`` / size / type.
- ``stream_preview_requires`` is a tuple of field groups; a streamed draft
  is previewable once every field of any one group is a non-blank string.
  Until then it has no renderable payload, and a draft whose closing tag
  never arrives is completed (missing optional fields take their schema
  defaults) only when previewable.
- ``parse_error_message`` is the author feedback when the tag body does
  not parse.

Logic unique to one type uses at most these four hooks:

- ``authored_content_preparer(content, previous, author)`` (async)
  prepares model-authored content (streamed tags, ``update_artifact``) before persistence validation.
  ``previous`` is the saved content a revision replaces; ``author`` is the per-stream
  ``AuthoredArtifactContent`` whose ``conversation_id`` and dataset
  lookups (``resolve_dataset_refs``, ``resolve_dataset_ref``) are shared by
  every artifact of one response. ``content_preparer`` remains the
  persistence-time derivation for every write of an owned type.
- ``editable_content_view`` (``EditableContentView(project, restore)``) is
  the projection of saved content the agent reads and edits, for content
  that cannot be expressed as read-only keys, and its restore onto saved
  content.
- ``after_create(artifact)`` (async) is server work, such as recording audio, started in the background
  once an artifact created with its content is committed. Such an artifact is saved with
  ``stream_status="executing"``, and the hook owns every later state, including the terminal one.
- ``view_definition(content)`` (sync) returns the ``ArtifactViewDefinition``
  naming the view-controllable maps and visuals of a saved artifact, or
  ``None`` when it has none.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import inspect
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, NamedTuple, get_args

from pydantic import ValidationError
from typing_extensions import NotRequired, ReadOnly, TypedDict

from agentflow_core.artifacts.action_specs import (
    ActionSpec,
    ArtifactToolActionConfig,
    ContentEditAction,
    EventAction,
    StateAction,
    ToolAction,
)
from agentflow_core.artifacts.defaults import (
    ArtifactAfterCreate,
    ArtifactAutoOpen,
    ArtifactBackendActionRoute,
    ArtifactCacheRefNormalizer,
    ArtifactContentPreparer,
    ArtifactDefault,
    ArtifactExportFormat,
    ArtifactViewDefiner,
    AuthoredContentPreparer,
    EditableContentView,
    ProgressPhraseInput,
    discovering_artifact_name,
    normalize_progress_phrases,
    register_default,
)
from agentflow_core.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS, Summarizer
from agentflow_core.artifacts.type_names import ARTIFACT_TYPE_MAX_LENGTH, ARTIFACT_TYPE_PATTERN
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME

if TYPE_CHECKING:
    from pydantic import BaseModel

_ACTION_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")
_POLICY_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# An authored type's teaching body is its tag contract, read whole before the
# first tag (``load_artifact_spec``), so it is capped where it is produced
# rather than paged where it is read. The largest bundled spec is ~4k chars.
MAX_ARTIFACT_SPEC_BODY_CHARS = 32_000
_AUTO_OPEN_VALUES = frozenset(get_args(ArtifactAutoOpen))
_EXPORT_FORMAT_VALUES = frozenset(get_args(ArtifactExportFormat))
_DISPLAY_MODE_VALUES = {"panel", "inline"}

# In-memory registries populated at import time by ``@artifact``. These are
# the source of truth for the per-event contract (event action names + their
# summary schemas + follow-up behavior) and for the content schema of the artifact's ``content``
# dict. None of this is persisted to the per-tenant ``artifacts`` table —
# the contract is code-owned, not tenant-configurable.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact while artifact modules import
_EVENT_ACTIONS: dict[str, frozenset[str]] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact while artifact modules import
_EVENT_SCHEMAS: dict[str, dict[str, type[BaseModel]]] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact while artifact modules import
_EVENT_FOLLOW_UP_ACTIONS: dict[str, frozenset[str]] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact while artifact modules import
_CONTENT_SCHEMAS: dict[str, type[BaseModel]] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact while artifact modules import
_STATE_SCHEMAS: dict[str, type[BaseModel]] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact while artifact modules import
_CONTENT_EDIT_ACTIONS: dict[str, ContentEditAction] = {}
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @artifact while artifact modules import
_TOOL_ACTIONS: dict[tuple[str, str], ArtifactToolActionConfig] = {}


class ArtifactFieldError(TypedDict):
    """One field error: a pydantic ``ErrorDetails`` or a service-authored check, which may omit ``input``."""

    type: ReadOnly[str]
    loc: ReadOnly[tuple[int | str, ...]]
    msg: ReadOnly[str]
    input: ReadOnly[NotRequired[Any]]
    ctx: ReadOnly[NotRequired[dict[str, Any]]]
    url: ReadOnly[NotRequired[str]]


class ArtifactStateValidationError(ValueError):
    """Raised when artifact runtime state does not match its declared schema."""

    def __init__(self, name: str, errors: Sequence[ArtifactFieldError]) -> None:
        self.type_name = name
        self.errors = errors
        super().__init__(f"State for artifact type '{name}' does not match its declared schema.")


class ArtifactContentValidationError(ValueError):
    """Raised when artifact content does not match its declared schema."""

    def __init__(self, name: str, errors: Sequence[ArtifactFieldError]) -> None:
        self.type_name = name
        self.errors = errors
        super().__init__(f"Content for artifact type '{name}' does not match its declared schema.")

    @property
    def feedback(self) -> str:
        """Bounded field-level feedback for the authoring agent or an explicit edit failure."""
        return "\n".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in self.errors[:8])


def get_event_actions(name: str) -> frozenset[str]:
    """Event-only action names for a given artifact type (empty if none)."""
    return _EVENT_ACTIONS.get(name, frozenset())


def get_event_schema(name: str, action_name: str) -> type[BaseModel] | None:
    """Summary schema for a ``(type, event_action)`` pair, if one was declared."""
    return _EVENT_SCHEMAS.get(name, {}).get(action_name)


def get_event_action_triggers_follow_up(name: str, action_name: str) -> bool:
    """Whether a declared event action should prompt an immediate follow-up."""
    return action_name in _EVENT_FOLLOW_UP_ACTIONS.get(name, frozenset())


def get_content_schema(name: str) -> type[BaseModel] | None:
    """Pydantic model describing the artifact's ``content`` dict, if declared."""
    return _CONTENT_SCHEMAS.get(name)


def get_state_schema(name: str) -> type[BaseModel] | None:
    """Pydantic model describing the artifact's runtime ``state`` dict, if declared."""
    return _STATE_SCHEMAS.get(name)


def get_content_edit_action(name: str) -> ContentEditAction | None:
    """Return the content-edit promotion contract for an artifact type."""
    return _CONTENT_EDIT_ACTIONS.get(name)


def get_artifact_tool_action_config(
    name: str,
    action_name: str,
) -> ArtifactToolActionConfig | None:
    """Return the declared tool execution contract for an artifact action."""
    return _TOOL_ACTIONS.get((name, action_name))


def artifact_tool_action_configs_for_type(name: str) -> tuple[ArtifactToolActionConfig, ...]:
    """Return every tool-backed action declared for one artifact type."""
    return tuple(config for (configured_type, _action_name), config in _TOOL_ACTIONS.items() if configured_type == name)


def artifact_tool_action_config_for_completed_state(
    name: str,
    completed_state: str,
) -> ArtifactToolActionConfig | None:
    """Resolve the tool action whose successful transition owns a state key."""
    matches = [
        config for config in artifact_tool_action_configs_for_type(name) if config.completed_state == completed_state
    ]
    if len(matches) > 1:
        raise ValueError(
            f"Artifact type {name!r} declares multiple tool actions for completed state {completed_state!r}"
        )
    return matches[0] if matches else None


def artifact_tool_action_managed_state_keys(name: str) -> frozenset[str]:
    """Return state keys reserved by tool-backed actions for one artifact type."""
    keys: set[str] = set()
    for config in artifact_tool_action_configs_for_type(name):
        keys.update(config.managed_state_keys)
    return frozenset(keys)


def is_tool_backed_artifact_type(name: str) -> bool:
    """Whether any backend action on this artifact type executes a tool."""
    return bool(artifact_tool_action_configs_for_type(name))


def normalize_artifact_state(name: str, state: dict) -> dict:
    """Validate an artifact state dict through its declared schema and return the schema's JSON dump.

    Unknown artifact types, or types without a state schema, pass through unchanged. The schema is the one place
    that defines the state's defaults and accepted values.
    """
    schema = get_state_schema(name)
    if schema is None:
        return state
    try:
        return schema.model_validate(state).model_dump(mode="json")
    except ValidationError as exc:
        raise ArtifactStateValidationError(name, exc.errors()) from exc


PREVIOUS_CONTENT_CONTEXT_KEY = "previous_content"


def normalize_artifact_content(name: str, content: dict, *, previous: dict | None = None) -> dict:
    """Validate and normalize artifact content through its declared schema.

    Unknown artifact types, or types without a content schema, pass through unchanged, as in
    ``normalize_artifact_state``; persistence paths enforce the contracts the generated manifests publish.

    ``previous`` is the saved content this content replaces (``None`` for new content). Schemas
    read it from the validation context under ``PREVIOUS_CONTENT_CONTEXT_KEY`` so parts a save
    leaves unchanged keep the contract they were saved under.
    """
    schema = get_content_schema(name)
    if schema is None:
        return content
    try:
        return schema.model_validate(content, context={PREVIOUS_CONTENT_CONTEXT_KEY: previous}).model_dump(mode="json")
    except ValidationError as exc:
        raise ArtifactContentValidationError(name, exc.errors()) from exc


def _validate_artifact_identity(
    name: str,
    *,
    label: str,
    description: str,
    auto_open: ArtifactAutoOpen,
    display_mode: str,
    progress_update_interval_bytes: int,
    content_edit_action: ContentEditAction | None,
) -> None:
    folder = discovering_artifact_name.get()
    if folder is not None and folder != name:
        raise ValueError(f"Artifact folder {folder!r} must declare @artifact(name={folder!r}, ...), got {name!r}.")
    if not name or not ARTIFACT_TYPE_PATTERN.fullmatch(name):
        raise ValueError(
            f"@artifact(name={name!r}) must be lowercase alphanumeric with underscores "
            f"(pattern: {ARTIFACT_TYPE_PATTERN.pattern}); the type doubles as the LLM-emitted XML tag name."
        )
    if len(name) > ARTIFACT_TYPE_MAX_LENGTH:
        raise ValueError(f"@artifact(name={name!r}) exceeds {ARTIFACT_TYPE_MAX_LENGTH} chars.")
    if not label:
        raise ValueError(f"@artifact(name={name!r}) requires a non-empty label.")
    if not description or not description.strip():
        raise ValueError(
            f"@artifact(name={name!r}) requires a non-empty description — the 1–2 sentence "
            "Level-1 catalog summary (what the artifact is and when to use it) surfaced in "
            "<available_artifacts>. The full tag contract lives in the teaching body loaded on demand via "
            "load_artifact_spec."
        )
    if auto_open not in _AUTO_OPEN_VALUES:
        raise ValueError(f"@artifact(name={name!r}) auto_open must be one of {sorted(_AUTO_OPEN_VALUES)!r}.")
    if display_mode not in _DISPLAY_MODE_VALUES:
        raise ValueError(f"@artifact(name={name!r}) display_mode must be one of {sorted(_DISPLAY_MODE_VALUES)!r}.")
    if progress_update_interval_bytes <= 0:
        raise ValueError(f"@artifact(name={name!r}) progress_update_interval_bytes must be greater than zero.")
    if content_edit_action is not None and not _ACTION_NAME_PATTERN.fullmatch(content_edit_action.action_name):
        raise ValueError(
            f"@artifact(name={name!r}) content_edit_action.action_name must match {_ACTION_NAME_PATTERN.pattern}."
        )


def _validate_artifact_hooks(
    name: str,
    *,
    llm_authored: bool,
    authored_content_preparer: AuthoredContentPreparer | None,
    after_create: ArtifactAfterCreate | None,
    view_definition: ArtifactViewDefiner | None,
    accepts_attachments: bool,
    stream_preview_requires: Sequence[Sequence[str]],
    parse_error_message: str | None,
    editable_content_view: EditableContentView | None,
    cache_ref_normalizer: ArtifactCacheRefNormalizer | None,
    cache_ref_sources: Sequence[str],
) -> None:
    if not isinstance(llm_authored, bool):
        raise TypeError(f"@artifact(name={name!r}) llm_authored must be bool.")
    if authored_content_preparer is not None and not inspect.iscoroutinefunction(authored_content_preparer):
        raise TypeError(f"@artifact(name={name!r}) authored_content_preparer must be an async function.")
    if after_create is not None and not inspect.iscoroutinefunction(after_create):
        raise TypeError(f"@artifact(name={name!r}) after_create must be an async function.")
    if view_definition is not None and (not callable(view_definition) or inspect.iscoroutinefunction(view_definition)):
        raise TypeError(f"@artifact(name={name!r}) view_definition must be a synchronous function.")
    if not isinstance(accepts_attachments, bool):
        raise TypeError(f"@artifact(name={name!r}) accepts_attachments must be bool.")
    if isinstance(stream_preview_requires, str) or any(
        isinstance(group, str) or not group or not all(isinstance(key, str) and key for key in group)
        for group in stream_preview_requires
    ):
        raise TypeError(f"@artifact(name={name!r}) stream_preview_requires must be a sequence of field-name groups.")
    if parse_error_message is not None and (not isinstance(parse_error_message, str) or not parse_error_message):
        raise TypeError(f"@artifact(name={name!r}) parse_error_message must be a non-empty string.")
    if editable_content_view is not None and not isinstance(editable_content_view, EditableContentView):
        raise TypeError(f"@artifact(name={name!r}) editable_content_view must be an EditableContentView.")
    if cache_ref_normalizer is not None and not callable(cache_ref_normalizer):
        raise TypeError(f"@artifact(name={name!r}) cache_ref_normalizer must be callable.")
    if cache_ref_normalizer is not None and inspect.iscoroutinefunction(cache_ref_normalizer):
        raise TypeError(f"@artifact(name={name!r}) cache_ref_normalizer must be synchronous.")
    if isinstance(cache_ref_sources, str) or not all(
        isinstance(source, str) and source for source in cache_ref_sources
    ):
        raise TypeError(f"@artifact(name={name!r}) cache_ref_sources must be a sequence of tool names.")


def _register_code_owned_contracts(
    name: str,
    fn: Summarizer,
    split: _SplitActions,
    tool_actions: dict[str, ArtifactToolActionConfig],
    content_schema: type[BaseModel] | None,
    state_schema: type[BaseModel] | None,
    content_edit_action: ContentEditAction | None,
) -> None:
    _SUMMARIZERS[name] = fn
    _STRICT_TYPES.add(name)
    if split.event_names:
        _EVENT_ACTIONS[name] = frozenset(split.event_names)
    if split.event_schemas:
        _EVENT_SCHEMAS[name] = dict(split.event_schemas)
    if split.event_follow_up_actions:
        _EVENT_FOLLOW_UP_ACTIONS[name] = frozenset(split.event_follow_up_actions)
    if content_schema is not None:
        _CONTENT_SCHEMAS[name] = content_schema
    if state_schema is not None:
        _STATE_SCHEMAS[name] = state_schema
    if content_edit_action is not None:
        _CONTENT_EDIT_ACTIONS[name] = content_edit_action
    for key in tuple(_TOOL_ACTIONS):
        if key[0] == name and key[1] not in tool_actions:
            _TOOL_ACTIONS.pop(key)
    for action_name, tool_action_config in tool_actions.items():
        existing_tool_action = _TOOL_ACTIONS.get((name, action_name))
        if existing_tool_action is not None and existing_tool_action != tool_action_config:
            raise ValueError(f"Duplicate tool action registration for {name}.{action_name} with a different contract.")
        _TOOL_ACTIONS[(name, action_name)] = tool_action_config


class _SplitActions(NamedTuple):
    state_actions: dict[str, str | None]
    event_names: set[str]
    event_schemas: dict[str, type[BaseModel]]
    event_follow_up_actions: set[str]


class _ArtifactKeys(NamedTuple):
    backend_actions: tuple[str, ...]
    backend_action_routes: dict[str, ArtifactBackendActionRoute]
    server_managed_state_keys: frozenset[str]
    server_managed_content_keys: frozenset[str]
    derived_content_keys: frozenset[str]
    content_attributes: frozenset[str]


def _validate_artifact_keys(
    name: str,
    *,
    backend_actions: Sequence[str],
    backend_action_routes: Mapping[str, ArtifactBackendActionRoute] | None,
    server_managed_state_keys: Sequence[str],
    server_managed_content_keys: Sequence[str],
    derived_content_keys: Sequence[str],
    content_attributes: Sequence[str],
    content_preparer: ArtifactContentPreparer | None,
    content_schema: type[BaseModel] | None,
    supports_streaming: bool,
) -> _ArtifactKeys:
    validated_backend_actions = tuple(
        _validate_action_name(name, action, field_name="backend_actions") for action in backend_actions
    )
    if len(validated_backend_actions) != len(set(validated_backend_actions)):
        raise ValueError(f"@artifact(name={name!r}) backend_actions cannot contain duplicates.")
    validated_backend_action_routes = _validate_backend_action_routes(
        name,
        validated_backend_actions,
        backend_action_routes,
    )
    validated_managed_state_keys = _validate_policy_keys(
        name,
        server_managed_state_keys,
        field_name="server_managed_state_keys",
    )
    validated_managed_content_keys = _validate_policy_keys(
        name,
        server_managed_content_keys,
        field_name="server_managed_content_keys",
    )
    validated_derived_content_keys = _validate_policy_keys(
        name, derived_content_keys, field_name="derived_content_keys"
    )
    _validate_derived_content(
        validated_derived_content_keys,
        managed_content_keys=validated_managed_content_keys,
        content_preparer=content_preparer,
        content_schema=content_schema,
        supports_streaming=supports_streaming,
    )
    validated_content_attributes = _validate_policy_keys(
        name,
        content_attributes,
        field_name="content_attributes",
    )
    return _ArtifactKeys(
        backend_actions=validated_backend_actions,
        backend_action_routes=validated_backend_action_routes,
        server_managed_state_keys=validated_managed_state_keys,
        server_managed_content_keys=validated_managed_content_keys,
        derived_content_keys=validated_derived_content_keys,
        content_attributes=validated_content_attributes,
    )


def _registered_teaching_body(name: str, fn: Summarizer, spec: str | None, *, llm_authored: bool) -> str:
    existing = _SUMMARIZERS.get(name)
    if existing is not None and existing is not fn:
        raise ValueError(
            f"Duplicate @artifact registration for type {name!r}: a different summarizer "
            "is already registered. Rename the type or remove the conflicting registration."
        )
    teaching = _resolve_teaching_body(name, fn, spec)
    body_problem = artifact_spec_body_problem(teaching) if llm_authored else None
    if body_problem is not None:
        raise ValueError(
            f"@artifact(name={name!r}) teaching body {body_problem}. An authored type needs its "
            "tag contract in spec=, a sibling PROMPT.md, or the summarizer's docstring; load_artifact_spec "
            "serves it whole."
        )
    return teaching


def artifact(
    *,
    name: str,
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
    progress_updates: Sequence[ProgressPhraseInput] = (),
    progress_update_interval_bytes: int = 1600,
    backend_actions: Sequence[str] = (),
    backend_action_routes: Mapping[str, ArtifactBackendActionRoute] | None = None,
    tool_actions: dict[str, ToolAction] | None = None,
    server_managed_state_keys: Sequence[str] = (),
    server_managed_content_keys: Sequence[str] = (),
    derived_content_keys: Sequence[str] = (),
    content_preparer: ArtifactContentPreparer | None = None,
    authored_content_preparer: AuthoredContentPreparer | None = None,
    after_create: ArtifactAfterCreate | None = None,
    accepts_attachments: bool = False,
    stream_preview_requires: Sequence[Sequence[str]] = (),
    parse_error_message: str | None = None,
    editable_content_view: EditableContentView | None = None,
    view_definition: ArtifactViewDefiner | None = None,
    llm_authored: bool = True,
    export_formats: Sequence[ArtifactExportFormat] = (),
    default_export_format: ArtifactExportFormat | None = None,
    required_tools: Sequence[str] = (),
    required_skills: Sequence[str] = (),
    authoring_skill: str | None = None,
    cache_ref_normalizer: ArtifactCacheRefNormalizer | None = None,
    cache_ref_sources: Sequence[str] = (),
    content_attributes: Sequence[str] = (),
    description: str,
    spec: str | None = None,
    agent: str | list[str] | None = None,
) -> Callable[[Summarizer], Summarizer]:
    """Register an artifact type; the module docstring documents the decorated function and every argument."""
    _validate_artifact_identity(
        name,
        label=label,
        description=description,
        auto_open=auto_open,
        display_mode=display_mode,
        progress_update_interval_bytes=progress_update_interval_bytes,
        content_edit_action=content_edit_action,
    )
    split = _split_actions(name, actions)
    review_action_names = _validate_review_actions(
        name, requires_review, review_resolves_on, known_action_names=set(split.state_actions) | split.event_names
    )
    default_agents = _validate_default_agents(name, agent)
    validated_required_tools = _validate_required_resource_names("required_tools", required_tools)
    validated_required_skills = _validate_required_resource_names("required_skills", required_skills)
    if authoring_skill is not None:
        validated_required_skills = _validate_required_resource_names(
            "required_skills", (*validated_required_skills, authoring_skill)
        )
    normalized_progress_updates = normalize_progress_phrases(progress_updates, owner_label=f"@artifact(name={name!r})")
    keys = _validate_artifact_keys(
        name,
        backend_actions=backend_actions,
        backend_action_routes=backend_action_routes,
        server_managed_state_keys=server_managed_state_keys,
        server_managed_content_keys=server_managed_content_keys,
        derived_content_keys=derived_content_keys,
        content_attributes=content_attributes,
        content_preparer=content_preparer,
        content_schema=content_schema,
        supports_streaming=supports_streaming,
    )
    _validate_artifact_hooks(
        name,
        llm_authored=llm_authored,
        authored_content_preparer=authored_content_preparer,
        after_create=after_create,
        view_definition=view_definition,
        accepts_attachments=accepts_attachments,
        stream_preview_requires=stream_preview_requires,
        parse_error_message=parse_error_message,
        editable_content_view=editable_content_view,
        cache_ref_normalizer=cache_ref_normalizer,
        cache_ref_sources=cache_ref_sources,
    )
    validated_export_formats = _validate_export_formats(name, export_formats, default_export_format)
    validated_tool_actions = _validate_tool_actions(
        name, tool_actions, keys.backend_actions, split.state_actions, content_schema
    )

    def decorator(fn: Summarizer) -> Summarizer:
        teaching = _registered_teaching_body(name, fn, spec, llm_authored=llm_authored)
        _register_code_owned_contracts(
            name, fn, split, validated_tool_actions, content_schema, state_schema, content_edit_action
        )
        register_default(
            ArtifactDefault(
                name=name,
                description=description,
                body=teaching,
                label=label,
                icon=icon,
                default_status=default_status,
                in_progress_status=in_progress_status,
                actions=split.state_actions,
                requires_review=requires_review,
                review_resolves_on=review_action_names,
                supports_streaming=supports_streaming,
                display_mode=display_mode,
                auto_open="never" if display_mode == "inline" else auto_open,
                stream_progress=stream_progress,
                stream_result=stream_result,
                progress_updates=normalized_progress_updates,
                progress_update_interval_bytes=progress_update_interval_bytes,
                summarizer_name=name,
                default_agents=default_agents,
                backend_actions=keys.backend_actions,
                backend_action_routes=keys.backend_action_routes,
                server_managed_state_keys=keys.server_managed_state_keys,
                server_managed_content_keys=keys.server_managed_content_keys,
                derived_content_keys=keys.derived_content_keys,
                content_preparer=content_preparer,
                authored_content_preparer=authored_content_preparer,
                after_create=after_create,
                accepts_attachments=accepts_attachments,
                stream_preview_requires=tuple(tuple(group) for group in stream_preview_requires),
                parse_error_message=parse_error_message,
                editable_content_view=editable_content_view,
                view_definition=view_definition,
                llm_authored=llm_authored,
                export_formats=validated_export_formats,
                default_export_format=default_export_format,
                required_tools=validated_required_tools,
                required_skills=validated_required_skills,
                authoring_skill=authoring_skill,
                cache_ref_normalizer=cache_ref_normalizer,
                cache_ref_sources=frozenset(cache_ref_sources),
                content_attributes=keys.content_attributes,
            )
        )
        return fn

    return decorator


def _split_actions(name: str, actions: dict[str, ActionSpec] | None) -> _SplitActions:
    """Split the unified ``actions`` dict into its two trigger modes.

    State actions become ``ArtifactDefault.actions`` (the DB-persisted flat dict the state-diff path reads); event
    actions, their summary schemas and follow-up flags go to the in-memory registries.
    """
    state_actions: dict[str, str | None] = {}
    event_action_names: set[str] = set()
    event_schemas: dict[str, type[BaseModel]] = {}
    event_follow_up_actions: set[str] = set()
    for action_name, spec in (actions or {}).items():
        if not isinstance(action_name, str) or not _ACTION_NAME_PATTERN.fullmatch(action_name):
            raise ValueError(
                f"@artifact(name={name!r}) actions[{action_name!r}] must match {_ACTION_NAME_PATTERN.pattern}."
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
                f"@artifact(name={name!r}) actions[{action_name!r}] must be StateAction(...) or "
                f"EventAction(...); got {spec.__class__.__name__}."
            )
    return _SplitActions(state_actions, event_action_names, event_schemas, event_follow_up_actions)


def _validate_review_actions(
    name: str, requires_review: bool, review_resolves_on: Sequence[str], *, known_action_names: set[str]
) -> tuple[str, ...]:
    review_action_names = tuple(review_resolves_on)
    if requires_review and not review_action_names:
        raise ValueError(
            f"@artifact(name={name!r}) requires_review=True requires at least one review_resolves_on action."
        )
    for action_name in review_action_names:
        _validate_action_name(name, action_name, field_name="review_resolves_on")
        if action_name not in known_action_names:
            raise ValueError(
                f"@artifact(name={name!r}) review_resolves_on entry {action_name!r} must also be declared in actions."
            )
    return review_action_names


def _validate_required_resource_names(field_name: str, names: Sequence[str]) -> tuple[str, ...]:
    if isinstance(names, str) or not isinstance(names, Sequence):
        raise TypeError(f"@artifact {field_name} must be a sequence of exact resource names")
    if any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name) for name in names):
        raise ValueError(f"@artifact {field_name} contains an invalid resource name")
    if len(names) != len(set(names)):
        raise ValueError(f"@artifact {field_name} cannot contain duplicates")
    return tuple(names)


def _validate_derived_content(
    derived_content_keys: frozenset[str],
    *,
    managed_content_keys: frozenset[str],
    content_preparer: ArtifactContentPreparer | None,
    content_schema: type[BaseModel] | None,
    supports_streaming: bool,
) -> None:
    if content_preparer is not None and not inspect.iscoroutinefunction(content_preparer):
        raise TypeError("Artifact content_preparer must be an async function.")
    if not derived_content_keys:
        return
    if content_preparer is None or supports_streaming:
        raise ValueError("Derived artifact content requires a content_preparer and supports_streaming=False.")
    if derived_content_keys & managed_content_keys:
        raise ValueError("Derived and immutable artifact content keys must be disjoint.")
    if content_schema is None:
        raise ValueError("Derived artifact content requires a content_schema.")
    if any(
        key not in content_schema.model_fields or content_schema.model_fields[key].is_required()
        for key in derived_content_keys
    ):
        raise ValueError("Derived content fields must be declared in content_schema with defaults.")


def _validate_tool_actions(
    name: str,
    tool_actions: dict[str, ToolAction] | None,
    backend_actions: tuple[str, ...],
    state_actions: dict[str, str | None],
    content_schema: type[BaseModel] | None,
) -> dict[str, ArtifactToolActionConfig]:
    """Build each declared ``ToolAction`` into its artifact-qualified config; managed state keys never overlap."""
    validated_tool_actions: dict[str, ArtifactToolActionConfig] = {}
    managed_state_owners: dict[str, str] = {}
    for action_name, tool_action in (tool_actions or {}).items():
        _validate_action_name(name, action_name, field_name="tool_actions")
        if action_name not in backend_actions:
            raise ValueError(
                f"@artifact(name={name!r}) tool_actions[{action_name!r}] must also be declared in backend_actions."
            )
        if not isinstance(tool_action, ToolAction):
            raise TypeError(
                f"@artifact(name={name!r}) tool_actions[{action_name!r}] must be ToolAction(...); "
                f"got {tool_action.__class__.__name__}."
            )
        if not tool_action.tool_names:
            raise ValueError(f"@artifact(name={name!r}) tool_actions[{action_name!r}].tool_names cannot be empty.")
        for tool_name in tool_action.tool_names:
            if not isinstance(tool_name, str) or not _ACTION_NAME_PATTERN.fullmatch(tool_name):
                raise ValueError(
                    f"@artifact(name={name!r}) tool_actions[{action_name!r}] contains invalid tool name {tool_name!r}."
                )
        if len(set(tool_action.tool_names)) != len(tool_action.tool_names):
            raise ValueError(f"@artifact(name={name!r}) tool_actions[{action_name!r}] contains duplicate tool names.")
        for field_name in ("completed_state", "in_progress_state", "discarded_state"):
            state_name = getattr(tool_action, field_name)
            if state_name is None and field_name == "discarded_state":
                continue
            _validate_action_name(name, state_name, field_name=f"tool_actions[{action_name!r}].{field_name}")
        if (
            isinstance(tool_action.lease_timeout_seconds, bool)
            or not isinstance(tool_action.lease_timeout_seconds, int)
            or tool_action.lease_timeout_seconds <= 0
        ):
            raise ValueError(
                f"@artifact(name={name!r}) "
                f"tool_actions[{action_name!r}].lease_timeout_seconds must be a positive integer."
            )
        for field_name in ("completed_state", "discarded_state"):
            state_name = getattr(tool_action, field_name)
            if state_name is not None and state_name not in state_actions:
                raise ValueError(
                    f"@artifact(name={name!r}) tool_actions[{action_name!r}].{field_name} must also "
                    "be declared as a StateAction."
                )
        config = ArtifactToolActionConfig(
            artifact_type=name,
            action_name=action_name,
            tool_names=tuple(tool_action.tool_names),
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
                    f"@artifact(name={name!r}) tool_actions[{action_name!r}] derives state key "
                    f"{state_key!r} from both {existing_field} and {field_name}."
                )
            local_state_owners[state_key] = field_name
        for state_key in config.managed_state_keys:
            existing_owner = managed_state_owners.get(state_key)
            if existing_owner is not None:
                raise ValueError(
                    f"@artifact(name={name!r}) tool actions {existing_owner!r} and "
                    f"{action_name!r} both manage state key {state_key!r}."
                )
            managed_state_owners[state_key] = action_name
        validated_tool_actions[action_name] = config
    if validated_tool_actions and content_schema is None:
        raise ValueError(
            f"@artifact(name={name!r}) tool_actions requires a content_schema so reviewed "
            "snapshots have an exact contract."
        )
    return validated_tool_actions


def _validate_action_name(name: str, action_name: object, *, field_name: str) -> str:
    if not isinstance(action_name, str) or not _ACTION_NAME_PATTERN.fullmatch(action_name):
        raise ValueError(
            f"@artifact(name={name!r}) {field_name} entry {action_name!r} must match {_ACTION_NAME_PATTERN.pattern}."
        )
    return action_name


def _validate_backend_action_routes(
    name: str,
    backend_actions: tuple[str, ...],
    routes: Mapping[str, ArtifactBackendActionRoute] | None,
) -> dict[str, ArtifactBackendActionRoute]:
    if routes is None:
        routes = {}
    if not isinstance(routes, Mapping):
        raise TypeError(f"@artifact(name={name!r}) backend_action_routes must be a mapping.")
    action_names = set(backend_actions)
    route_names = set(routes)
    if route_names != action_names:
        raise ValueError(
            f"@artifact(name={name!r}) backend_action_routes must exactly match backend_actions; "
            f"missing={sorted(action_names - route_names)}, unknown={sorted(route_names - action_names)}."
        )
    validated: dict[str, ArtifactBackendActionRoute] = {}
    for action_name, route in routes.items():
        _validate_action_name(name, action_name, field_name="backend_action_routes")
        if not isinstance(route, ArtifactBackendActionRoute):
            raise TypeError(
                f"@artifact(name={name!r}) backend_action_routes[{action_name!r}] must be "
                "ArtifactBackendActionRoute(...)."
            )
        validated[action_name] = route
    return validated


def _validate_policy_keys(name: str, keys: Sequence[str], *, field_name: str) -> frozenset[str]:
    if isinstance(keys, str):
        raise TypeError(f"@artifact(name={name!r}) {field_name} must be a sequence of field names.")
    values = tuple(keys)
    if len(values) != len(set(values)):
        raise ValueError(f"@artifact(name={name!r}) {field_name} cannot contain duplicates.")
    for key in values:
        if not isinstance(key, str) or not _POLICY_KEY_PATTERN.fullmatch(key):
            raise ValueError(
                f"@artifact(name={name!r}) {field_name} entry {key!r} must match {_POLICY_KEY_PATTERN.pattern}."
            )
    return frozenset(values)


def _validate_export_formats(
    name: str,
    formats: Sequence[ArtifactExportFormat],
    default_format: ArtifactExportFormat | None,
) -> frozenset[ArtifactExportFormat]:
    if isinstance(formats, str):
        raise TypeError(f"@artifact(name={name!r}) export_formats must be a sequence of formats.")
    values = tuple(formats)
    if len(values) != len(set(values)):
        raise ValueError(f"@artifact(name={name!r}) export_formats cannot contain duplicates.")
    invalid = sorted(format for format in values if format not in _EXPORT_FORMAT_VALUES)
    if invalid:
        raise ValueError(f"@artifact(name={name!r}) export_formats contains unsupported formats: {invalid}.")
    if default_format is not None and default_format not in values:
        raise ValueError(f"@artifact(name={name!r}) default_export_format must be declared in export_formats.")
    return frozenset(values)


def _validate_default_agents(name: str, agent: str | list[str] | None) -> list[str]:
    if agent is None:
        return [MAIN_AGENT_NAME]
    if isinstance(agent, str):
        if not agent or agent != agent.strip():
            raise ValueError(f"@artifact(name={name!r}) agent must be a non-empty canonical agent name.")
        default_agents = [agent]
    elif isinstance(agent, list):
        default_agents = []
        seen: set[str] = set()
        for index, agent_name in enumerate(agent):
            if not isinstance(agent_name, str):
                raise TypeError(
                    f"@artifact(name={name!r}) agent[{index}] must be str; got {type(agent_name).__name__}."
                )
            if not agent_name or agent_name != agent_name.strip():
                raise ValueError(f"@artifact(name={name!r}) agent[{index}] must be a non-empty canonical agent name.")
            if agent_name in seen:
                raise ValueError(f"@artifact(name={name!r}) agent entries must be unique; duplicate {agent_name!r}.")
            seen.add(agent_name)
            default_agents.append(agent_name)
    else:
        raise TypeError(f"@artifact(name={name!r}) agent must be str | list[str] | None.")

    return default_agents


def artifact_spec_body_problem(body: str) -> str | None:
    """Why an authored artifact type's teaching body cannot be served whole, or ``None`` when it can."""
    if not body.strip():
        return "is empty"
    if len(body) > MAX_ARTIFACT_SPEC_BODY_CHARS:
        return f"is {len(body):,} characters; the limit is {MAX_ARTIFACT_SPEC_BODY_CHARS:,}"
    return None


def _resolve_teaching_body(name: str, fn: Summarizer, spec: str | None) -> str:
    """Return the teaching body for an ``@artifact`` function.

    ``spec`` is the code-built body and must be the type's only body source.
    Otherwise declare a sibling ``PROMPT.md`` in the same folder as ARTIFACT.py
    or a summarizer docstring, never both. Markdown is convenient for content
    that includes XML tags, backticks, and multi-paragraph guidance. Fallback
    uses the decorated function's docstring (``inspect.cleandoc`` strips the
    common indent left by the source layout).

    Returns an empty string when none is available, which registration
    rejects for an authored (``llm_authored``) type.
    """
    prompt_path = _sibling_prompt_md(fn)
    if spec is not None:
        if not isinstance(spec, str):
            raise TypeError(f"@artifact(name={name!r}) spec must be str.")
        if prompt_path is not None or fn.__doc__:
            raise ValueError(
                f"@artifact(name={name!r}) passes spec= and also has a "
                f"{'sibling PROMPT.md' if prompt_path is not None else 'summarizer docstring'}; "
                "declare the teaching body in exactly one place."
            )
        return spec.strip()
    if prompt_path is not None:
        if fn.__doc__:
            raise ValueError(
                f"@artifact(name={name!r}) has both a sibling PROMPT.md and a summarizer docstring; "
                "declare the teaching body in exactly one place."
            )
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
    "ArtifactFieldError",
    "MAX_ARTIFACT_SPEC_BODY_CHARS",
    "ArtifactContentValidationError",
    "ArtifactStateValidationError",
    "artifact",
    "artifact_spec_body_problem",
    "artifact_tool_action_config_for_completed_state",
    "artifact_tool_action_configs_for_type",
    "artifact_tool_action_managed_state_keys",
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
