"""
Centralized artifact summarizer registry.

Each artifact type has a summarizer ``content -> dict`` that extracts preview
fields for the context writer, streaming middleware, and cache-ref expansion.
Summarizers are registered by name; the ``artifacts.summarizer_name`` column
on each row points to the function to invoke.

``@artifact`` in ``framework.artifacts.specs`` is the sole registration path.
Each ``artifacts/<type>/ARTIFACT.py`` file bundles metadata + teaching prompt
+ summarizer in one declaration and writes into ``_SUMMARIZERS`` and
``_STRICT_TYPES`` atomically. ``_STRICT_TYPES`` makes a missing lookup raise
instead of silently falling back to passthrough.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

Summarizer = Callable[[dict[str, Any]], dict[str, Any]]

_SUMMARIZERS: dict[str, Summarizer] = {}

# Types whose summarizer MUST be registered. Every registration path adds
# here; a missing lookup raises KeyError instead of silently falling back to
# passthrough.
_STRICT_TYPES: set[str] = set()
_MAX_FALLBACK_SUMMARY_CHARS = 2000
_MAX_FALLBACK_FIELDS = 20

# Keys an artifact's content may carry a human-facing title under, in priority order.
_ARTIFACT_TITLE_CONTENT_KEYS = ("title", "name", "label", "subject")


def artifact_title(content: dict[str, Any]) -> str | None:
    """Return the first non-empty string title an artifact's content carries.

    Scans ``_ARTIFACT_TITLE_CONTENT_KEYS`` in priority order, returning the
    stripped value of the first key whose value is a non-empty string, or
    ``None`` when no titled key is present.
    """
    for key in _ARTIFACT_TITLE_CONTENT_KEYS:
        value = content.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def get_summarizer(name: str | None) -> Summarizer:
    """Look up a summarizer by name.

    - Known type → return the registered function.
    - Strict type with a missing summarizer → raise KeyError (registration bug).
    - Unknown type (never registered) → log a warning and fall back to
      passthrough.
    """
    if name and name in _SUMMARIZERS:
        return _SUMMARIZERS[name]
    if name and name in _STRICT_TYPES:
        raise KeyError(
            f"Artifact type {name!r} is declared strict but no summarizer is "
            f"registered. This indicates a registration ordering bug."
        )
    if name:
        logger.warning(
            f"No summarizer registered for artifact type {name!r}; using passthrough. "
            "Register via @artifact (preferred) in artifacts/<type>/ARTIFACT.py.",
            event="artifact.summarizer.missing",
            data={"type": name},
        )
    return _passthrough


def artifact_module(name: str) -> str | None:
    """Module that registered the ``@artifact`` type ``name``, or ``None`` when unregistered."""
    summarizer = _SUMMARIZERS.get(name)
    return summarizer.__module__ if summarizer is not None else None


def is_registered(name: str) -> bool:
    """Public predicate for registration status — lets callers like
    ``compute_artifact_preview`` short-circuit unknown types without
    importing the private ``_SUMMARIZERS`` dict or routing through the
    passthrough path in ``get_summarizer``.
    """
    return name in _SUMMARIZERS


def _passthrough(content: dict[str, Any]) -> dict[str, Any]:
    title = artifact_title(content)
    if title is None:
        title = "Artifact content"

    fields: dict[str, str] = {}
    for key, value in content.items():
        if len(fields) >= _MAX_FALLBACK_FIELDS:
            break
        if key.startswith("_"):
            continue
        try:
            rendered = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            rendered = str(value)
        if rendered:
            fields[str(key)] = rendered[:_MAX_FALLBACK_SUMMARY_CHARS]

    return {
        "title": title[:240],
        "fields": fields,
    }


__all__ = ["Summarizer", "artifact_module", "get_summarizer", "is_registered"]
