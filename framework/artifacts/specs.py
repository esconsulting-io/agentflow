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
      - Its body summarizes artifact content into a compact preview dict.
      - Its teaching prompt — surfaced to the LLM via the
        ``available_artifacts`` system block — comes from a sibling
        ``PROMPT.md`` in the same folder as the ARTIFACT.py if present,
        otherwise from the decorated function's docstring.

    Parameters mirror ``ArtifactDefault`` minus ``name`` (taken from ``type``),
    ``body`` (resolved from PROMPT.md or docstring), and ``summarizer_name``
    (always equal to ``type`` so the dict lookup is stable).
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
        teaching = _resolve_teaching_body(fn)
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


__all__ = ["artifact"]
