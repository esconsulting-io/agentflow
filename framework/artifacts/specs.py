"""
`@artifact` decorator — filesystem-discovered registration analog of
`@prompt_block` / `SKILL.md` for artifact types.

Each `artifacts/<type>/ARTIFACT.py` file defines one `@artifact`-decorated
summarizer function. The decorator:

  - **docstring** becomes the teaching prompt (`ArtifactDefault.body`), which
    the `prompts/available_artifacts/PROMPT.py` block surfaces to the LLM.
  - **function body** becomes the summarizer, registered into `_SUMMARIZERS`
    under the same name as the type.
  - **kwargs** carry the metadata (label, icon, actions, status labels, etc.)
    that the bootstrap upserts into the tenant `artifacts` table.

Registering a type via `@artifact` also adds its name to `_STRICT_TYPES` so
a missing-summarizer lookup raises instead of silently falling back to
passthrough — matching the fail-loud behavior skills picked up in #288.

Framework-shipped types each live in ``artifacts/<type>/ARTIFACT.py``. The
``@register_summarizer`` decorator remains available as a low-level escape
hatch for tests and other edge cases.
"""

from __future__ import annotations

from collections.abc import Callable
import inspect
import re

from framework.artifacts.defaults import ArtifactDefault, register_default
from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS, Summarizer

# Snake-case, matching ``app/endpoints/artifact_types.py::_NAME_PATTERN``.
# Artifact names double as XML tag names the LLM emits (``<my_type>...``)
# and as keys for the Python summarizer registry — underscores keep both
# uses clean; hyphens would force tag quoting + block Python identifier pairing.
_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")
_MAX_NAME_LENGTH = 64


def artifact(
    *,
    type: str,
    label: str,
    icon: str = "sparkles",
    default_status: str = "Draft",
    streaming_status: str = "",
    actions: dict[str, str | None] | None = None,
    supports_streaming: bool = True,
    display_mode: str = "panel",
    description: str = "",
    agent: list[str] | None = None,
) -> Callable[[Summarizer], Summarizer]:
    """Register an artifact type: metadata + teaching prompt + summarizer.

    The decorated function:
      - Its docstring is the teaching prompt shown to the LLM via the
        `available_artifacts` system prompt block.
      - Its body summarizes artifact content into a compact preview dict.

    Parameters mirror ``ArtifactDefault`` minus ``name`` (taken from ``type``),
    ``body`` (taken from the docstring), and ``summarizer_name`` (always equal
    to ``type`` so the dict lookup is stable).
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

    type_name = type  # ``type`` is shadowed by the kwarg below.

    def decorator(fn: Summarizer) -> Summarizer:
        existing = _SUMMARIZERS.get(type_name)
        if existing is not None and existing is not fn:
            raise ValueError(
                f"Duplicate @artifact registration for type {type_name!r}: a different summarizer "
                "is already registered. Rename the type or remove the conflicting registration."
            )
        # Use ``inspect.cleandoc`` (not ``textwrap.dedent``) so the common
        # docstring shape — first line inline with ``"""``, subsequent lines
        # indented 4 spaces — comes out clean. ``dedent`` takes the minimum
        # common indent across ALL lines, so a zero-indent first line blocks
        # it from stripping the 4-space indent on the rest.
        teaching = inspect.cleandoc(fn.__doc__ or "")
        _SUMMARIZERS[type_name] = fn
        _STRICT_TYPES.add(type_name)
        register_default(
            ArtifactDefault(
                name=type_name,
                description=description or label,
                body=teaching,
                label=label,
                icon=icon,
                default_status=default_status,
                streaming_status=streaming_status,
                actions=dict(actions or {}),
                supports_streaming=supports_streaming,
                display_mode=display_mode,
                summarizer_name=type_name,
                default_agents=list(agent or []),
            )
        )
        return fn

    return decorator


__all__ = ["artifact"]
