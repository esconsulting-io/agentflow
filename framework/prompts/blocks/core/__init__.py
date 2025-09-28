"""Core prompt blocks for fundamental agent identity and behavior."""

from framework.prompts.blocks.core.answer_format import ANSWER_FORMAT
from framework.prompts.blocks.core.background import BACKGROUND
from framework.prompts.blocks.core.communication import COMMUNICATION
from framework.prompts.blocks.core.instructions import INSTRUCTIONS
from framework.prompts.blocks.core.role import ROLE

__all__ = [
    "ROLE",
    "BACKGROUND",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
]
