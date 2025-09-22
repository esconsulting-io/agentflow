"""
ConversationStore abstraction for sub-agent threaded history.

Provides a simple interface to load/store conversation messages.
Implementations handle their own memory management internally.
"""

from abc import ABC, abstractmethod
from typing import Any


class ConversationStore(ABC):
    """
    Clean interface for sub-agent threaded conversation storage.

    Implementations should be safe for concurrent access per thread_key.
    """

    @abstractmethod
    def load_messages(self, thread_key: str) -> list[dict[str, Any]]:
        """Return stored messages for a thread in agent chat format."""
        pass

    @abstractmethod
    def store_messages(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Store the complete conversation history for a thread."""
        pass

    @abstractmethod
    def apply_memory_management(self, thread_key: str) -> None:
        """
        Apply memory management (pruning/summarization) to stored messages.
        Uses the same logic as main agents.
        """
        pass

    @abstractmethod
    def reset_thread(self, thread_key: str) -> None:
        """Clear all data for a thread key."""
        pass


def build_thread_key(conversation_id: str | None, callee_id: str) -> str | None:
    """
    Build a stable thread key using only the conversation_id and callee.
    Returns None if conversation_id is missing.
    """
    if not conversation_id:
        return None
    return f"{conversation_id}::{callee_id}"
