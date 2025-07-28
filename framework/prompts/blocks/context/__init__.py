"""Context blocks for dynamic content injection."""

from .datetime import get_datetime_context
from .examples import get_examples_context  
from .custom import get_custom_context

__all__ = [
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
] 