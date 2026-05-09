"""
Prompt block package.

Static block content lives in ``prompts/static/<name>/PROMPT.md`` at the
repo root; dynamic ``@prompt_block`` async functions live in
``prompts/dynamic/<name>/PROMPT.py``. ``framework.prompts.discovery.discover_prompts``
walks both subtrees at startup. Customer extension paths (configured via
``ADDITIONAL_CONTENT_PATHS``) follow the same ``static/`` + ``dynamic/`` layout.

This module triggers filesystem discovery and eagerly imports the artifacts
package so their registration side-effects run before any prompt renders.
"""

from framework.content_paths import customer_prompt_roots
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.discovery import default_prompt_root, discover_prompts

logger = get_logger()


def get_block_category(block_id: str) -> str:
    """Get the category for a block ID. Delegates to the registry."""
    return prompt_block_registry.get_block_category(block_id)


_default_prompt_root = default_prompt_root()
for _root in [_default_prompt_root, *customer_prompt_roots()]:
    _discovery = discover_prompts(_root, skip_existing=_root != _default_prompt_root)
    if _discovery.errors:
        for _path, _err in _discovery.errors.items():
            logger.warning(f"Prompt discovery error at {_path}: {_err}")

# Eagerly import the artifacts package so its registration side-effects run
# before any prompt block renders.
import framework.artifacts  # noqa: E402, F401

__all__ = [
    "get_block_category",
]
