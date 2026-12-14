"""Public prompt authoring contracts."""

from framework.context.prompt_text import xml_attr
from framework.prompts.block_registry import PromptContext, prompt_block, static_block, wrap_prompt_block
from framework.prompts.errors import PromptBlockEmpty, SkipPromptBlockCache

__all__ = [
    "PromptBlockEmpty",
    "PromptContext",
    "SkipPromptBlockCache",
    "prompt_block",
    "static_block",
    "wrap_prompt_block",
    "xml_attr",
]
