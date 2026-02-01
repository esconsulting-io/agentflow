"""
PostgreSQL-backed ConversationStore for sub-agent threaded history.

Stores sub-agent conversation threads in the messages table using thread_key
in the extra_metadata field for efficient querying.
"""

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_store import ConversationStore

logger = get_logger()


def _run_async(coro):
    """
    Run async coroutine from sync context.
    
    Warning: Only use from truly synchronous contexts (no running event loop).
    Prefer async methods when in async code.
    """
    import asyncio
    try:
        loop = asyncio.get_running_loop()
        # Already in async context - this won't work properly
        logger.warning("_run_async called from async context - use async methods directly")
        raise RuntimeError("Cannot run async from within async context. Use async methods.")
    except RuntimeError:
        # No running loop - safe to create one
        return asyncio.run(coro)


class PostgreSQLConversationStore(ConversationStore):
    """
    PostgreSQL-backed conversation store for sub-agent threads.

    Stores messages in the database with thread_key metadata for efficient
    retrieval and persistence across restarts.
    
    Note: Prefer async methods (*_async) when calling from async code.
    Sync methods are provided for compatibility but have limitations.
    """

    def __init__(self):
        """Initialize the PostgreSQL conversation store."""
        self._db = None

    async def _get_db(self):
        """Get database connection (cached)."""
        if self._db is None:
            self._db = await get_database()
        return self._db

    # -------------------------------------------------------------------------
    # Sync methods (for ConversationStore ABC compliance)
    # These delegate to async implementations via _run_async
    # -------------------------------------------------------------------------

    def load_messages(self, thread_key: str) -> list[dict[str, Any]]:
        """Load messages (sync). Prefer load_messages_async() in async code."""
        try:
            return _run_async(self.load_messages_async(thread_key))
        except Exception as e:
            logger.error(f"Failed to load messages for thread {thread_key}: {e}")
            return []

    def store_messages(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Store messages (sync). Prefer store_messages_async() in async code."""
        try:
            _run_async(self.store_messages_async(thread_key, messages))
        except Exception as e:
            logger.error(f"Failed to store messages for thread {thread_key}: {e}")

    def apply_memory_management(self, thread_key: str) -> None:
        """Apply memory management (sync). Prefer apply_memory_management_async() in async code."""
        try:
            _run_async(self.apply_memory_management_async(thread_key))
        except Exception as e:
            logger.error(f"Error applying memory management to thread {thread_key}: {e}")

    def reset_thread(self, thread_key: str) -> None:
        """Reset thread (sync). Prefer reset_thread_async() in async code."""
        try:
            _run_async(self.reset_thread_async(thread_key))
        except Exception as e:
            logger.error(f"Failed to reset thread {thread_key}: {e}")

    # -------------------------------------------------------------------------
    # Async methods (primary implementations)
    # -------------------------------------------------------------------------

    async def load_messages_async(self, thread_key: str) -> list[dict[str, Any]]:
        """Load messages for a thread from database."""
        try:
            return await self._load_messages_impl(thread_key)
        except Exception as e:
            logger.error(f"Failed to load messages for thread {thread_key}: {e}")
            return []

    async def _load_messages_impl(self, thread_key: str) -> list[dict[str, Any]]:
        """Async implementation of load_messages."""
        try:
            db = await self._get_db()

            # Query messages with this thread_key from extra_metadata
            if hasattr(db, "async_session_factory"):
                async with db.async_session_factory() as session:
                    # Query messages where extra_metadata contains the thread_key
                    result = await session.execute(
                        text(
                            """
                            SELECT role, content, tool_calls, tool_call_id, timestamp
                            FROM messages
                            WHERE extra_metadata->>'thread_key' = :thread_key
                            ORDER BY timestamp ASC
                        """
                        ),
                        {"thread_key": thread_key},
                    )
                    rows = result.fetchall()

                    # Convert to agent chat format
                    messages = []
                    for row in rows:
                        msg = {
                            "role": row[0],
                            "content": row[1],
                        }
                        if row[2]:  # tool_calls
                            # Deserialize from JSON if stored as string
                            tool_calls = row[2]
                            if isinstance(tool_calls, str):
                                tool_calls = json.loads(tool_calls)
                            msg["tool_calls"] = tool_calls
                        if row[3]:  # tool_call_id
                            msg["tool_call_id"] = row[3]
                        messages.append(msg)

                    logger.debug(f"Loaded {len(messages)} messages for thread {thread_key}")
                    return messages

            return []
        except Exception as e:
            logger.error(f"Error loading messages for thread {thread_key}: {e}")
            return []

    async def store_messages_async(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Store messages for a thread to database."""
        try:
            await self._store_messages_impl(thread_key, messages)
        except Exception as e:
            logger.error(f"Failed to store messages for thread {thread_key}: {e}")

    async def _store_messages_impl(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Implementation of store_messages."""
        try:
            db = await self._get_db()

            if hasattr(db, "async_session_factory"):
                # Extract conversation_id from thread_key (format: "conversation_id::agent_id")
                parts = thread_key.split("::")
                if len(parts) != 2:
                    logger.error(f"Invalid thread_key format: {thread_key}")
                    return

                conversation_id = parts[0]

                async with db.async_session_factory() as session:
                    # Delete existing messages for this thread
                    await session.execute(
                        text(
                            """
                            DELETE FROM messages
                            WHERE extra_metadata->>'thread_key' = :thread_key
                        """
                        ),
                        {"thread_key": thread_key},
                    )

                    # Insert new messages
                    for msg in messages:
                        message_id = f"msg_{uuid.uuid4().hex[:12]}"

                        # Serialize tool_calls to JSON if present
                        tool_calls = msg.get("tool_calls")
                        if tool_calls is not None:
                            tool_calls = json.dumps(tool_calls)

                        await session.execute(
                            text(
                                """
                                INSERT INTO messages
                                (message_id, conversation_id, role, content, tool_calls,
                                 tool_call_id, timestamp, extra_metadata)
                                VALUES
                                (:message_id, :conversation_id, :role, :content, :tool_calls,
                                 :tool_call_id, :timestamp, :extra_metadata)
                            """
                            ),
                            {
                                "message_id": message_id,
                                "conversation_id": conversation_id,
                                "role": msg.get("role", "user"),
                                "content": msg.get("content", ""),
                                "tool_calls": tool_calls,
                                "tool_call_id": msg.get("tool_call_id"),
                                "timestamp": datetime.now(timezone.utc),
                                "extra_metadata": json.dumps({"thread_key": thread_key}),
                            },
                        )

                    await session.commit()
                    logger.debug(f"Stored {len(messages)} messages for thread {thread_key}")
        except Exception as e:
            logger.error(f"Error storing messages for thread {thread_key}: {e}")

    async def apply_memory_management_async(self, thread_key: str) -> None:
        """Apply memory management to thread messages."""
        try:
            messages = await self.load_messages_async(thread_key)
            if not messages:
                return

            # Use same defaults as sub-agent (no LLM service, so summarization disabled)
            memory_config = MemoryConfig(
                max_conversation_messages=50,
                target_conversation_messages=30,
                preserve_recent_turns=10,
                enable_summarization=False,
            )
            manager = ConversationMemoryManager(config=memory_config, llm_service=None)
            managed_messages = await manager.manage_conversation_history(messages)

            # Only store back if messages changed
            if len(managed_messages) != len(messages):
                await self.store_messages_async(thread_key, managed_messages)
                logger.debug(
                    f"Applied memory management to thread {thread_key}: "
                    f"{len(messages)} -> {len(managed_messages)} messages"
                )
        except Exception as e:
            logger.error(f"Error applying memory management to thread {thread_key}: {e}")

    async def reset_thread_async(self, thread_key: str) -> None:
        """Clear all messages for a thread."""
        try:
            await self._reset_thread_impl(thread_key)
        except Exception as e:
            logger.error(f"Failed to reset thread {thread_key}: {e}")

    async def _reset_thread_impl(self, thread_key: str) -> None:
        """Implementation of reset_thread."""
        try:
            db = await self._get_db()

            if hasattr(db, "async_session_factory"):
                async with db.async_session_factory() as session:
                    await session.execute(
                        text(
                            """
                            DELETE FROM messages
                            WHERE extra_metadata->>'thread_key' = :thread_key
                        """
                        ),
                        {"thread_key": thread_key},
                    )
                    await session.commit()
                    logger.debug(f"Reset thread {thread_key}")
        except Exception as e:
            logger.error(f"Error resetting thread {thread_key}: {e}")
