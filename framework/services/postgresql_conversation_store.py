"""
PostgreSQL-backed ConversationStore for sub-agent threaded history.

Stores sub-agent conversation threads in the messages table using thread_key
in the extra_metadata field for efficient querying.
"""

import json
import uuid
from datetime import datetime
from typing import Any

from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_store import ConversationStore

logger = get_logger()


class PostgreSQLConversationStore(ConversationStore):
    """
    PostgreSQL-backed conversation store for sub-agent threads.

    Stores messages in the database with thread_key metadata for efficient
    retrieval and persistence across restarts.
    """

    def __init__(self):
        """Initialize the PostgreSQL conversation store."""
        self._db = None

    async def _get_db(self):
        """Get database connection (cached)."""
        if self._db is None:
            self._db = await get_database()
        return self._db

    def load_messages(self, thread_key: str) -> list[dict[str, Any]]:
        """
        Load messages for a thread from database.

        Note: This is synchronous to match the interface, but internally
        uses async database operations. In practice, this is called from
        async contexts where we can use asyncio.run or similar.
        """
        import asyncio

        try:
            # Get or create event loop
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

            # Run the async load
            return loop.run_until_complete(self._load_messages_async(thread_key))
        except Exception as e:
            logger.error(f"Failed to load messages for thread {thread_key}: {e}")
            return []

    async def _load_messages_async(self, thread_key: str) -> list[dict[str, Any]]:
        """Async implementation of load_messages."""
        try:
            db = await self._get_db()

            # Query messages with this thread_key from extra_metadata
            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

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
                            msg["tool_calls"] = row[2]
                        if row[3]:  # tool_call_id
                            msg["tool_call_id"] = row[3]
                        messages.append(msg)

                    logger.debug(f"Loaded {len(messages)} messages for thread {thread_key}")
                    return messages

            return []
        except Exception as e:
            logger.error(f"Error loading messages for thread {thread_key}: {e}")
            return []

    def store_messages(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """
        Store messages for a thread to database.

        This replaces ALL messages for the thread. We delete existing messages
        and insert the new ones to ensure consistency.
        """
        import asyncio

        try:
            # Get or create event loop
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

            # Run the async store
            loop.run_until_complete(self._store_messages_async(thread_key, messages))
        except Exception as e:
            logger.error(f"Failed to store messages for thread {thread_key}: {e}")

    async def _store_messages_async(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Async implementation of store_messages."""
        try:
            db = await self._get_db()

            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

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
                                "tool_calls": msg.get("tool_calls"),
                                "tool_call_id": msg.get("tool_call_id"),
                                "timestamp": datetime.utcnow(),
                                "extra_metadata": json.dumps({"thread_key": thread_key}),
                            },
                        )

                    await session.commit()
                    logger.debug(f"Stored {len(messages)} messages for thread {thread_key}")
        except Exception as e:
            logger.error(f"Error storing messages for thread {thread_key}: {e}")

    def apply_memory_management(self, thread_key: str) -> None:
        """
        Apply memory management to thread messages.

        Loads messages, applies memory management logic, and stores back.
        """
        try:
            messages = self.load_messages(thread_key)
            if not messages:
                return

            # Use same defaults as sub-agent
            memory_config = MemoryConfig(
                max_total_messages=50,
                target_messages=30,
                preserve_recent_turns=10,
                preserve_system_messages=True,
                preserve_tool_call_context=True,
                max_consecutive_tool_calls=5,
            )
            manager = ConversationMemoryManager(config=memory_config, llm_service=None)
            managed_messages = manager.manage_conversation_history(messages)

            # Only store back if messages changed
            if len(managed_messages) != len(messages):
                self.store_messages(thread_key, managed_messages)
                logger.debug(
                    f"Applied memory management to thread {thread_key}: "
                    f"{len(messages)} -> {len(managed_messages)} messages"
                )
        except Exception as e:
            logger.error(f"Error applying memory management to thread {thread_key}: {e}")

    def reset_thread(self, thread_key: str) -> None:
        """Clear all messages for a thread."""
        import asyncio

        try:
            # Get or create event loop
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

            # Run the async reset
            loop.run_until_complete(self._reset_thread_async(thread_key))
        except Exception as e:
            logger.error(f"Failed to reset thread {thread_key}: {e}")

    async def _reset_thread_async(self, thread_key: str) -> None:
        """Async implementation of reset_thread."""
        try:
            db = await self._get_db()

            if hasattr(db, "async_session_factory"):
                from sqlalchemy import text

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
