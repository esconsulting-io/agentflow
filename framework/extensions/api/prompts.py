"""Public prompt authoring contracts."""

from framework.prompts.block_registry import (
    PromptBlockEmpty,
    PromptContext,
    SkipPromptBlockCache,
    prompt_block,
    static_block,
    wrap_prompt_block,
)
from framework.prompts.utils import xml_attr

__all__ = [
    "PromptBlockEmpty",
    "PromptContext",
    "SkipPromptBlockCache",
    "prompt_block",
    "static_block",
    "wrap_prompt_block",
    "xml_attr",
]
