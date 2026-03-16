"""
Conversation-scoped in-memory cache for large tool results.

Stores full tool result data so only compact summaries need to live
in the LLM conversation history, saving context window space.
The middleware can later resolve a cache_id back to the items array
for inline artifact expansion.
"""

import uuid
from typing import Any


class ResultCache:
    """Conversation-scoped cache for large tool results."""

    MAX_PER_CONVERSATION = 50

    def __init__(self) -> None:
        # conversation_id → cache_id → {data, items_key}
        self._store: dict[str, dict[str, dict]] = {}

    def store(
        self,
        conversation_id: str,
        data: dict,
        *,
        items_key: str | None = None,
    ) -> str:
        """Store result, return cache_id (format: cr_<uuid12>).

        Args:
            conversation_id: Conversation scope.
            data: Full tool result dict.
            items_key: Dot-path to the items list inside *data*
                       (e.g. "records", "meetings", "tasks.data").
                       Used by get_items() for artifact expansion.
        """
        cache_id = f"cr_{uuid.uuid4().hex[:12]}"
        bucket = self._store.setdefault(conversation_id, {})

        # Evict oldest entries if over limit (dict preserves insertion order)
        while len(bucket) >= self.MAX_PER_CONVERSATION:
            oldest_key = next(iter(bucket))
            del bucket[oldest_key]

        bucket[cache_id] = {"data": data, "items_key": items_key}
        return cache_id

    def get(self, conversation_id: str, cache_id: str) -> dict | None:
        """Retrieve full cached result dict."""
        bucket = self._store.get(conversation_id)
        if not bucket:
            return None
        entry = bucket.get(cache_id)
        return entry["data"] if entry else None

    def get_items(self, conversation_id: str, cache_id: str) -> list[Any] | None:
        """Retrieve just the items array for artifact expansion.

        Returns None if cache_id not found or no items_key was stored.
        """
        bucket = self._store.get(conversation_id)
        if not bucket:
            return None
        entry = bucket.get(cache_id)
        if not entry or not entry.get("items_key"):
            return None

        # Support dot-path keys like "tasks.data"
        obj: Any = entry["data"]
        for part in entry["items_key"].split("."):
            if isinstance(obj, dict):
                obj = obj.get(part)
            else:
                return None
        return obj if isinstance(obj, list) else None

    def clear_conversation(self, conversation_id: str) -> None:
        """Evict all entries for a conversation."""
        self._store.pop(conversation_id, None)


# Module-level singleton
_cache = ResultCache()


def get_result_cache() -> ResultCache:
    return _cache
