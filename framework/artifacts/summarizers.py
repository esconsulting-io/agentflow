"""
Centralized artifact summarizer registry.

Each artifact type has a summarizer ``(content, type) -> dict`` that extracts
preview fields for the context writer, streaming middleware, and cache-ref
expansion. Summarizers are registered by name; the ``artifacts.summarizer_name``
column on each row points to the function to invoke.

Two registration paths write into ``_SUMMARIZERS`` and ``_STRICT_TYPES``:

  - ``@artifact`` in ``framework.artifacts.specs`` — the primary path. Each
    ``artifacts/<type>/ARTIFACT.py`` file bundles metadata + teaching prompt
    + summarizer in one declaration.
  - ``_register_cache_ref_artifact`` in ``framework.decorators.tool`` — fires
    from ``@tool(cache_ref=True, summarizer=fn)`` to auto-register the
    tool's cache-ref artifact.

Both add to ``_STRICT_TYPES`` so a missing lookup raises instead of silently
falling back to passthrough.

``register_summarizer`` is still exported as a low-level escape hatch for
tests and edge cases that only need summarizer registration without full
artifact metadata. Prefer ``@artifact`` for production types.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

Summarizer = Callable[[dict[str, Any], str], dict[str, Any]]

_SUMMARIZERS: dict[str, Summarizer] = {}

# Types whose summarizer MUST be registered. Every registration path adds
# here; a missing lookup raises KeyError instead of silently falling back to
# passthrough.
_STRICT_TYPES: set[str] = set()


def register_summarizer(name: str) -> Callable[[Summarizer], Summarizer]:
    """Decorator. Adds ``fn`` to the lookup keyed on ``name`` and marks the
    type strict so a lookup miss raises.

    Low-level escape hatch. Prefer ``@artifact`` in
    ``framework.artifacts.specs`` for production types so metadata, teaching
    prompt, and summarizer stay co-located in one file.
    """

    def decorator(fn: Summarizer) -> Summarizer:
        _SUMMARIZERS[name] = fn
        _STRICT_TYPES.add(name)
        return fn

    return decorator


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


def _passthrough(content: dict[str, Any], _type: str) -> dict[str, Any]:
    return content


__all__ = ["Summarizer", "get_summarizer", "register_summarizer"]
