"""Execution-specific prompt blocks for planning, reasoning, and reflection."""

from .planning import PLANNING_PROMPT
from .reasoning import REASONING_PROMPT
from .reflection import REFLECTION_PROMPT
from .thinking_process import THINKING_PROCESS
from .self_review import SELF_REVIEW
from .speculative_parallel_calls import SPECULATIVE_PARALLEL_CALLS
from .explorer_overdrive import EXPLORER_OVERDRIVE

__all__ = [
    "PLANNING_PROMPT",
    "REASONING_PROMPT",
    "REFLECTION_PROMPT",
    "THINKING_PROCESS",
    "SELF_REVIEW",
    "SPECULATIVE_PARALLEL_CALLS",
    "EXPLORER_OVERDRIVE",
] 