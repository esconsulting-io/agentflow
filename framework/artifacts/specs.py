"""
`@artifact` decorator — filesystem-discovered registration analog of
`@prompt_block` / `SKILL.md` for artifact types.

Each `artifacts/<type>/ARTIFACT.py` file defines one `@artifact`-decorated
summarizer function. The decorator:

  - **teaching prompt** (``ArtifactDefault.body``) comes from a sibling
    ``PROMPT.md`` if present, otherwise from the decorated function's
    docstring. The ``available_artifacts`` system block surfaces it to the
    LLM. File-based prompts are recommended for anything longer than a line
    or two — editors give them syntax highlighting and avoid the Python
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

from collections.abc import Callable
import inspect
from pathlib import Path
import re

from framework.artifacts.defaults import ArtifactDefault, register_default
from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS, Summarizer

# Snake-case, matching ``app/endpoints/artifact_types.py::_NAME_PATTERN``.
# Artifact names double as XML tag names the LLM emits (``<my_type>...``)
# and as keys for the Python summarizer registry — underscores keep both
# uses clean; hyphens would force tag quoting + block Python identifier pairing.
_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")
_MAX_NAME_LENGTH = 64

# In-memory registry of per-event action names — separate from the DB-backed
# ``actions`` dict which drives the state-diff path
# (``_write_action_context_if_transitioned``). Multi-event artifacts (e.g.
# ``tasks_table``) declare events here so the endpoint can allowlist them
# without ever triggering the state-diff path on accidental state patches.
_EVENT_ACTIONS: dict[str, frozenset[str]] = {}


def get_event_actions(type_name: str) -> frozenset[str]:
    """Event-only action names for a given artifact type (empty if none)."""
    return _EVENT_ACTIONS.get(type_name, frozenset())


def artifact(
    *,
    type: str,
    label: str,
    icon: str = "sparkles",
    default_status: str = "Draft",
    streaming_status: str = "",
    actions: dict[str, str | None] | None = None,
    event_actions: set[str] | frozenset[str] | None = None,
    supports_streaming: bool = True,
    display_mode: str = "panel",
    description: str = "",
    agent: list[str] | None = None,
) -> Callable[[Summarizer], Summarizer]:
    """Register an artifact type: metadata + teaching prompt + summarizer.

    The decorated function:
      - Its body summarizes artifact content into a compact preview dict.
      - Its teaching prompt — surfaced to the LLM via the
        ``available_artifacts`` system block — comes from a sibling
        ``PROMPT.md`` in the same folder as the ARTIFACT.py if present,
        otherwise from the decorated function's docstring.

    ``actions`` declares state-diff actions (fired by
    ``_write_action_context_if_transitioned`` when a PATCH /state transitions
    a flag from falsy to truthy). ``event_actions`` declares per-event action
    names the ``POST /artifacts/{id}/action`` endpoint will allowlist — these
    never fire via state-diff. The two sets must be disjoint.

    Parameters mirror ``ArtifactDefault`` minus ``name`` (taken from ``type``),
    ``body`` (resolved from PROMPT.md or docstring), and ``summarizer_name``
    (always equal to ``type`` so the dict lookup is stable). ``event_actions``
    is in-memory only — not persisted to the ``artifacts`` table — because
    its contract is code-owned, not tenant-configurable.
    """
    if not type or not _NAME_PATTERN.match(type):
        raise ValueError(
            f"@artifact(type={type!r}) must be lowercase alphanumeric with underscores "
            f"(pattern: {_NAME_PATTERN.pattern}); the type doubles as the LLM-emitted XML tag name."
        )
    if len(type) > _MAX_NAME_LENGTH:
        raise ValueError(f"@artifact(type={type!r}) exceeds {_MAX_NAME_LENGTH} chars.")
    if not label:
        raise ValueError(f"@artifact(type={type!r}) requires a non-empty label.")

    actions_dict = dict(actions or {})
    events_set = frozenset(event_actions or ())
    for name in events_set:
        if not _NAME_PATTERN.match(name):
            raise ValueError(
                f"@artifact(type={type!r}) event_actions entry {name!r} must match {_NAME_PATTERN.pattern}."
            )
    overlap = events_set & actions_dict.keys()
    if overlap:
        raise ValueError(
            f"@artifact(type={type!r}) declares {sorted(overlap)!r} in both actions and event_actions; "
            "each action name must belong to exactly one path."
        )

    type_name = type  # ``type`` is shadowed by the kwarg below.

    def decorator(fn: Summarizer) -> Summarizer:
        existing = _SUMMARIZERS.get(type_name)
        if existing is not None and existing is not fn:
            raise ValueError(
                f"Duplicate @artifact registration for type {type_name!r}: a different summarizer "
                "is already registered. Rename the type or remove the conflicting registration."
            )
        teaching = _resolve_teaching_body(fn)
        _SUMMARIZERS[type_name] = fn
        _STRICT_TYPES.add(type_name)
        if events_set:
            _EVENT_ACTIONS[type_name] = events_set
        register_default(
            ArtifactDefault(
                name=type_name,
                description=description or label,
                body=teaching,
                label=label,
                icon=icon,
                default_status=default_status,
                streaming_status=streaming_status,
                actions=actions_dict,
                supports_streaming=supports_streaming,
                display_mode=display_mode,
                summarizer_name=type_name,
                default_agents=list(agent or []),
            )
        )
        return fn

    return decorator


def _resolve_teaching_body(fn: Summarizer) -> str:
    """Return the teaching body for an ``@artifact`` function.

    A sibling ``PROMPT.md`` in the same folder as the ARTIFACT.py wins when
    present — easier to author than a Python docstring for content that
    includes XML tags, backticks, and multi-paragraph guidance. Fallback is
    the decorated function's docstring (``inspect.cleandoc`` strips the
    common indent left by the source layout).

    Returns an empty string when neither is available — registration still
    succeeds so an artifact authored without any teaching text loads; the
    ``available_artifacts`` block simply has no body to surface.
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


__all__ = ["artifact", "get_event_actions"]
