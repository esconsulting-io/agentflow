"""
Runtime-injected prompt helpers.

Static content lives in ``prompts/<name>/PROMPT.md`` at the repo root and is
registered by ``framework.prompts.discovery.discover_prompts`` at startup.
Dynamic ``@prompt_block`` async functions live in ``prompts/<name>/PROMPT.py``
and are imported the same way.

What lives here:

* Sync renderers (``datetime``, ``examples``, ``custom``) — stateless Python
  functions called at prompt-build time, not always-on blocks.
* Helpers imported by non-block callers (``get_examples_context`` by
  ``PromptBuilder.build``; ``get_structured_output_enforcement`` by
  tool-invocation paths).
"""

from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.blocks.capabilities.structured_output_enforcement import (  # noqa: F401
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from framework.prompts.blocks.context.custom import get_custom_context
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context

logger = get_logger()

# ============================================================================
# Sync renderers — called on demand by PromptBuilder, not auto-included.
# ============================================================================
prompt_block_registry._register_sync_block(
    "datetime",
    get_datetime_context,
    category="context",
    description="Current date, time, and timezone (UTC + user-local) — rebuilt every turn",
)
prompt_block_registry._register_sync_block(
    "examples",
    get_examples_context,
    category="context",
    description="Example input/output pairs for few-shot prompting",
)
prompt_block_registry._register_sync_block(
    "custom",
    get_custom_context,
    category="context",
    description="Arbitrary additional context injected from agent configuration",
)


def get_block_category(block_id: str) -> str:
    """Get the category for a block ID. Delegates to the registry."""
    return prompt_block_registry.get_block_category(block_id)


# ============================================================================
# Trigger filesystem discovery of prompts/<name>/PROMPT.md and PROMPT.py.
# Filesystem registrations take precedence on name clashes via register-replace
# semantics.
# ============================================================================
from framework.content_paths import customer_prompt_roots  # noqa: E402
from framework.prompts.discovery import default_prompt_root, discover_prompts  # noqa: E402

for _root in [default_prompt_root(), *customer_prompt_roots()]:
    _discovery = discover_prompts(_root)
    if _discovery.errors:
        for _path, _err in _discovery.errors.items():
            logger.warning(f"Prompt discovery error at {_path}: {_err}")

# Eagerly import the artifacts package so its registration side-effects run
# before any prompt block renders.
import framework.artifacts  # noqa: E402, F401

__all__ = [
    "get_block_category",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
]
