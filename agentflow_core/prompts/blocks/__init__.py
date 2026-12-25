"""
Prompt block package.

Static block content lives in ``prompts/static/<name>/PROMPT.md`` at the
repo root; dynamic ``@prompt_block`` async functions live in
``prompts/dynamic/<name>/PROMPT.py``. ``framework.prompts.discovery.discover_prompts``
walks both subtrees at startup. Base and extension content paths follow the
same ``static/`` + ``dynamic/`` layout.

This module triggers filesystem discovery and eagerly imports the artifacts
package so their registration side-effects run before any prompt renders.
"""

from pathlib import Path

from agentflow_core.content_paths import ContentSource, content_sources
from agentflow_core.prompts.discovery import default_prompt_root, discover_prompts


def _discover_prompt_roots(sources: list[ContentSource]) -> None:
    for source in sources:
        if source.root is not None:
            discover_prompts(source.root, skip_existing=True, raise_on_failure=True, source_layer=source.layer)


# allow[ASYNC-3/module-global-state:import-time-registry]: filled by prompt discovery at import and extension startup
_discovered_extension_prompt_roots: set[Path] = set()


def discover_extension_prompts() -> None:
    """Discover descriptor-owned prompts after extensions are registered.

    Startup paths call this both when this package is first imported and again
    once extension registration completes; each root is scanned only once.
    """
    new_roots = [
        source
        for source in content_sources("prompts", framework_root=default_prompt_root())
        if source.layer == "extension"
        and source.root is not None
        and source.root not in _discovered_extension_prompt_roots
    ]
    _discover_prompt_roots(new_roots)
    _discovered_extension_prompt_roots.update(source.root for source in new_roots if source.root is not None)


_discover_prompt_roots(
    [
        source
        for source in content_sources("prompts", framework_root=default_prompt_root())
        if source.layer != "extension" and source.root is not None
    ]
)
discover_extension_prompts()

# Eagerly import the artifacts package so its registration side-effects run
# before any prompt block renders.
import agentflow_core.artifacts  # noqa: E402, F401

__all__ = [
    "discover_extension_prompts",
]
