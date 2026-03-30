"""Context blocks for dynamic content injection."""

from framework.prompts.blocks.context.custom import get_custom_context
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context

__all__ = [
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
]
