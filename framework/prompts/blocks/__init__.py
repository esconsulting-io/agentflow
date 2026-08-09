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

from config.settings import AGENTFLOW_STRICT_DISCOVERY
from framework.content_paths import base_prompt_roots, bundled_content_pack_prompt_roots, extension_prompt_roots
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.discovery import default_prompt_root, discover_prompts

logger = get_logger()


def get_block_category(block_id: str) -> str:
    """Get the category for a block ID. Delegates to the registry."""
    return prompt_block_registry.get_block_category(block_id)


def _discover_prompt_roots(roots: list[Path]) -> None:
    for root in roots:
        discovery = discover_prompts(
            root,
            skip_existing=True,
            raise_on_failure=AGENTFLOW_STRICT_DISCOVERY,
        )
        if discovery.errors:
            for path, error in discovery.errors.items():
                logger.warning(f"Prompt discovery error at {path}: {error}")


def discover_extension_prompts() -> None:
    """Discover descriptor-owned prompts after extensions are registered."""
    _discover_prompt_roots(extension_prompt_roots())


_discover_prompt_roots(
    [
        *base_prompt_roots(),
        default_prompt_root(),
        *bundled_content_pack_prompt_roots(),
    ]
)
discover_extension_prompts()

# Eagerly import the artifacts package so its registration side-effects run
# before any prompt block renders.
import framework.artifacts  # noqa: E402, F401

__all__ = [
    "discover_extension_prompts",
    "get_block_category",
]
