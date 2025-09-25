"""
In-memory implementation of ConversationStore for development.

Stores per-thread messages and full event logs. Messages are summarized/pruned
using the same ConversationMemoryManager the agents use. Event logs are retained.
"""

from threading import RLock
from typing import Any

from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
from framework.services.conversation_store import ConversationStore


class InMemoryConversationStore(ConversationStore):
    def __init__(self):
        # thread_key -> List[Dict] (just messages, like main agent)
        self._threads: dict[str, list[dict[str, Any]]] = {}
        self._locks: dict[str, RLock] = {}

    def _get_lock(self, thread_key: str) -> RLock:
        if thread_key not in self._locks:
            self._locks[thread_key] = RLock()
        return self._locks[thread_key]

    def load_messages(self, thread_key: str) -> list[dict[str, Any]]:
        with self._get_lock(thread_key):
            return list(self._threads.get(thread_key, []))

    def store_messages(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        with self._get_lock(thread_key):
            self._threads[thread_key] = list(messages)

    def apply_memory_management(self, thread_key: str) -> None:
        """Apply memory management using same defaults as main agent."""
        with self._get_lock(thread_key):
            messages = self._threads.get(thread_key, [])
            if messages:
                # Use same defaults as main agent's _execute_tool_calls
                memory_config = MemoryConfig(
                    max_total_messages=50,
                    target_messages=30,
                    preserve_recent_turns=10,
                    preserve_system_messages=True,
                    preserve_tool_call_context=True,
                    max_consecutive_tool_calls=5,
                )
                manager = ConversationMemoryManager(
                    config=memory_config, llm_service=None
                )
                self._threads[thread_key] = manager.manage_conversation_history(
                    messages
                )

    def reset_thread(self, thread_key: str) -> None:
        with self._get_lock(thread_key):
            if thread_key in self._threads:
                del self._threads[thread_key]
