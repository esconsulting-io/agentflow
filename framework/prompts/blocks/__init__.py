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

from framework.content_paths import base_content_roots, bundled_pack_content_roots, extension_content_roots
from framework.prompts.discovery import default_prompt_root, discover_prompts


def _discover_prompt_roots(roots: list[Path]) -> None:
    for root in roots:
        discover_prompts(root, skip_existing=True, raise_on_failure=True)


_discovered_extension_prompt_roots: set[Path] = set()


def discover_extension_prompts() -> None:
    """Discover descriptor-owned prompts after extensions are registered.

    Startup paths call this both when this package is first imported and again
    once extension registration completes; each root is scanned only once.
    """
    new_roots = [root for root in extension_content_roots("prompts") if root not in _discovered_extension_prompt_roots]
    _discover_prompt_roots(new_roots)
    _discovered_extension_prompt_roots.update(new_roots)


_discover_prompt_roots(
    [
        *base_content_roots("prompts"),
        default_prompt_root(),
        *bundled_pack_content_roots("prompts"),
    ]
)
discover_extension_prompts()

# Eagerly import the artifacts package so its registration side-effects run
# before any prompt block renders.
import framework.artifacts  # noqa: E402, F401

__all__ = [
    "discover_extension_prompts",
]
