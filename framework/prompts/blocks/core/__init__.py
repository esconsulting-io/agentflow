"""Core prompt blocks for fundamental agent identity and behavior."""

from .answer_format import ANSWER_FORMAT
from .background import BACKGROUND
from .communication import COMMUNICATION
from .instructions import INSTRUCTIONS
from .role import ROLE

__all__ = [
    "ROLE",
    "BACKGROUND",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
]
