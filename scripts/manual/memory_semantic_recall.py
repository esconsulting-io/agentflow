#!/usr/bin/env python3
"""Exercise real-provider archival dedup and semantic recall against Postgres.

Prerequisites: DATABASE_URL, TENANT, an embedding-provider API key, and a
migrated tenant database. All rows use unique owners and are soft-deleted on
exit.
"""

from __future__ import annotations

import asyncio
import os
import uuid

from agentflow_core.context.tool_context import set_tenant_context
from agentflow_core.database.connection import tenant_context
from agentflow_core.memory.memory_service import create_memory, delete_memory, recall_archival_matches


async def main() -> None:
    tenant = os.getenv("TENANT")
    if not os.getenv("DATABASE_URL") or not tenant:
        raise RuntimeError("DATABASE_URL and TENANT are required")

    owner = f"manual-memory-{uuid.uuid4().hex}"
    isolated_owner = f"manual-memory-{uuid.uuid4().hex}"
    agent_a = f"agent-{uuid.uuid4().hex}"
    agent_b = f"agent-{uuid.uuid4().hex}"
    created: list[tuple[str, str]] = []
    set_tenant_context(tenant)
    async with tenant_context(tenant):
        try:
            first = (
                await create_memory(
                    owner,
                    "Renewal sign-off authority sits with the VP of Finance.",
                    "archival",
                )
            ).memory
            created.append((owner, first.id))
            duplicate = (
                await create_memory(
                    owner,
                    "The VP of Finance owns renewal sign-off authority.",
                    "archival",
                )
            ).memory
            if duplicate.id != first.id:
                created.append((owner, duplicate.id))
            agent_memory = (
                await create_memory(
                    isolated_owner,
                    "This agent should use the weekly digest template.",
                    "archival",
                    scope="agent",
                    agent_id=agent_a,
                )
            ).memory
            created.append((isolated_owner, agent_memory.id))

            assert duplicate.id == first.id, "Near-duplicate archival write inserted instead of updating"
            semantic = await recall_archival_matches(owner, "who approves contract extensions", limit=5)
            assert semantic and any("Finance" in match.content for match in semantic)
            assert await recall_archival_matches(f"other-{owner}", "contract extensions", limit=5) is None
            assert (
                await recall_archival_matches(
                    isolated_owner,
                    "weekly digest template",
                    agent_id=agent_b,
                    limit=5,
                )
                is None
            )
            visible = await recall_archival_matches(
                isolated_owner,
                "weekly digest template",
                agent_id=agent_a,
                limit=5,
            )
            assert visible and any(match.agent_id == agent_a for match in visible)
            print("PASS memory: semantic recall, dedup update, user isolation, and agent isolation")
        finally:
            for user_id, memory_id in created:
                await delete_memory(user_id, memory_id)


if __name__ == "__main__":
    asyncio.run(main())
