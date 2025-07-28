"""Core prompt blocks for fundamental agent identity and behavior."""

from .role import ROLE
from .background import BACKGROUND, get_background
from .communication import COMMUNICATION
from .instructions import INSTRUCTIONS
from .answer_format import ANSWER_FORMAT

__all__ = [
    "ROLE",
    "BACKGROUND",
    "get_background", 
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
] 