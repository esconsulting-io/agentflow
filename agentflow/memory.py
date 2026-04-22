"""
AgentFlow SDK Memory

Agent memory block management.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class MemoryBlock:
    """A single memory block."""

    block_type: str
    content: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    updated_at: str | None = None

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> MemoryBlock:
        return cls(
            block_type=data.get("block_type", ""),
            content=data.get("content", ""),
            metadata=data.get("metadata") or {},
            updated_at=data.get("updated_at"),
        )


class Memory:
    """
    SDK interface for agent memory blocks.

    Memory blocks store persistent state across conversations.
    All operations are class-level since blocks are addressed by type.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        # List all memory blocks
        blocks = await af.Memory.list_blocks()

        # Get a specific block
        block = await af.Memory.get_block("user_preferences")

        # Update a block
        await af.Memory.update_block("user_preferences", {
            "content": "Prefers concise responses",
            "metadata": {"source": "explicit"},
        })

        # Delete a block
        await af.Memory.delete_block("user_preferences")
    """

    @classmethod
    async def list_blocks(cls, client: Client | None = None) -> list[MemoryBlock]:
        """
        List all memory blocks.

        Args:
            client: HTTP client (uses global client if not provided)

        Returns:
            List of MemoryBlock instances
        """
        client = client or Client.get_instance()
        response = await client.get("/api/v1/memory/blocks")
        blocks = response if isinstance(response, list) else response.get("blocks", [])
        return [MemoryBlock.from_api_response(b) for b in blocks]

    @classmethod
    async def get_block(
        cls,
        block_type: str,
        client: Client | None = None,
    ) -> MemoryBlock:
        """
        Get a specific memory block by type.

        Args:
            block_type: Block type identifier
            client: HTTP client (uses global client if not provided)

        Returns:
            MemoryBlock instance
        """
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/memory/blocks/{block_type}")
        return MemoryBlock.from_api_response(response)

    @classmethod
    async def update_block(
        cls,
        block_type: str,
        data: dict[str, Any],
        client: Client | None = None,
    ) -> MemoryBlock:
        """
        Update a memory block.

        Args:
            block_type: Block type identifier
            data: Block data (content, metadata, etc.)
            client: HTTP client (uses global client if not provided)

        Returns:
            Updated MemoryBlock instance
        """
        client = client or Client.get_instance()
        response = await client.put(f"/api/v1/memory/blocks/{block_type}", data)
        logger.info(f"Updated memory block '{block_type}'")
        return MemoryBlock.from_api_response(response)

    @classmethod
    async def delete_block(
        cls,
        block_type: str,
        client: Client | None = None,
    ) -> bool:
        """
        Delete a memory block.

        Args:
            block_type: Block type identifier
            client: HTTP client (uses global client if not provided)

        Returns:
            True if deleted
        """
        client = client or Client.get_instance()
        await client.delete(f"/api/v1/memory/blocks/{block_type}")
        logger.info(f"Deleted memory block '{block_type}'")
        return True
