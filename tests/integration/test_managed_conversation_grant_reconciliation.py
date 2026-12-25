from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationGrantData
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.conversation_grant_store import conversation_grant_id
from agentflow_core.database.migration_models import Conversation, ConversationGrant
from agentflow_core.database.postgresql import PostgreSQLSessionPool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

_MANAGED_SOURCES = frozenset({"conversation_access_visibility", "conversation_access_share"})


async def _conversation_grants(
    database: PostgreSQLSessionPool,
    conversation_id: str,
) -> list[ConversationGrant]:
    async with database.async_session_factory() as session:
        return list(
            (
                await session.execute(
                    select(ConversationGrant)
                    .where(ConversationGrant.conversation_id == conversation_id)
                    .order_by(ConversationGrant.created_at, ConversationGrant.id)
                )
            )
            .scalars()
            .all()
        )


async def _sync(
    conversation_id: str,
    access_grants: list[ConversationGrantData | dict[str, str]],
) -> None:
    await ConversationService.sync_managed_access_grants(
        conversation_id=conversation_id,
        access_grants=access_grants,
        managed_sources=_MANAGED_SOURCES,
    )


async def test_managed_grant_reconciliation_preserves_protected_rows_and_is_idempotent() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    conversation_id = f"conv_grant_mixed_{suffix}"
    owner_id = f"auth0|owner-{suffix}"
    direct_id = f"auth0|direct-{suffix}"
    shared_id = f"auth0|shared-{suffix}"
    stale_id = f"auth0|stale-{suffix}"
    new_id = f"auth0|new-{suffix}"

    try:
        async with database.async_session_factory() as session:
            session.add(
                Conversation(
                    id=conversation_id, origin_type="user_chat", title="Managed grant reconciliation", extra_metadata={}
                )
            )
            session.add_all(
                [
                    ConversationGrant(
                        id=f"cg_owner_{suffix}",
                        conversation_id=conversation_id,
                        grantee_type="user",
                        grantee_id=owner_id,
                        access_level="owner",
                        grant_source="owner",
                    ),
                    ConversationGrant(
                        id=f"cg_direct_{suffix}",
                        conversation_id=conversation_id,
                        grantee_type="user",
                        grantee_id=direct_id,
                        access_level="editor",
                        grant_source="direct_share",
                    ),
                    ConversationGrant(
                        id=f"cg_shared_{suffix}",
                        conversation_id=conversation_id,
                        grantee_type="user",
                        grantee_id=shared_id,
                        access_level="viewer",
                        grant_source="conversation_access_share",
                    ),
                    ConversationGrant(
                        id=f"cg_stale_{suffix}",
                        conversation_id=conversation_id,
                        grantee_type="user",
                        grantee_id=stale_id,
                        access_level="viewer",
                        grant_source="conversation_access_share",
                    ),
                    ConversationGrant(
                        id=f"cg_tenant_{suffix}",
                        conversation_id=conversation_id,
                        grantee_type="tenant",
                        grantee_id="*",
                        access_level="viewer",
                        grant_source="conversation_access_visibility",
                    ),
                ]
            )
            await session.commit()

        desired = [
            {
                "grantee_type": "user",
                "grantee_id": shared_id,
                "access_level": "viewer",
                "grant_source": "conversation_access_share",
            },
            {
                "grantee_type": "user",
                "grantee_id": shared_id,
                "access_level": "editor",
                "grant_source": "conversation_access_share",
            },
            {
                "grantee_type": "user",
                "grantee_id": direct_id,
                "access_level": "viewer",
                "grant_source": "conversation_access_share",
            },
            {
                "grantee_type": "user",
                "grantee_id": new_id,
                "access_level": "viewer",
                "grant_source": "conversation_access_share",
            },
        ]
        with patch(
            "agentflow_core.conversation_management.conversation_service.get_database",
            new=AsyncMock(return_value=database),
        ):
            await _sync(conversation_id, desired)

        first_rows = await _conversation_grants(database, conversation_id)
        first_active = {row.grantee_id: row for row in first_rows if row.revoked_at is None}
        assert set(first_active) == {owner_id, direct_id, shared_id, new_id}
        assert (first_active[owner_id].access_level, first_active[owner_id].grant_source) == ("owner", "owner")
        assert (first_active[direct_id].access_level, first_active[direct_id].grant_source) == (
            "editor",
            "direct_share",
        )
        assert (first_active[shared_id].access_level, first_active[shared_id].grant_source) == (
            "editor",
            "conversation_access_share",
        )
        assert first_active[new_id].id == conversation_grant_id(conversation_id, "user", new_id)
        first_state = {row.id: (row.updated_at, row.revoked_at) for row in first_rows}

        with patch(
            "agentflow_core.conversation_management.conversation_service.get_database",
            new=AsyncMock(return_value=database),
        ):
            await _sync(conversation_id, desired)

        second_rows = await _conversation_grants(database, conversation_id)
        assert {row.id: (row.updated_at, row.revoked_at) for row in second_rows} == first_state

        with patch(
            "agentflow_core.conversation_management.conversation_service.get_database",
            new=AsyncMock(return_value=database),
        ):
            await _sync(conversation_id, [])
        final_rows = await _conversation_grants(database, conversation_id)
        assert {row.grantee_id for row in final_rows if row.revoked_at is None} == {owner_id, direct_id}
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()
        await database.close()


async def test_managed_grant_reconciliation_rolls_back_revokes_when_upsert_fails() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    conversation_id = f"conv_grant_rollback_{suffix}"
    stale_id = f"auth0|stale-{suffix}"
    invalid_id = f"auth0|invalid-{suffix}"

    try:
        async with database.async_session_factory() as session:
            session.add(
                Conversation(
                    id=conversation_id, origin_type="user_chat", title="Managed grant rollback", extra_metadata={}
                )
            )
            session.add(
                ConversationGrant(
                    id=f"cg_stale_{suffix}",
                    conversation_id=conversation_id,
                    grantee_type="user",
                    grantee_id=stale_id,
                    access_level="viewer",
                    grant_source="conversation_access_share",
                )
            )
            await session.commit()

        with (
            patch(
                "agentflow_core.conversation_management.conversation_service.get_database",
                new=AsyncMock(return_value=database),
            ),
            pytest.raises(DBAPIError),
        ):
            await _sync(
                conversation_id,
                [
                    ConversationGrantData(
                        conversation_id=conversation_id,
                        grantee_type="user",
                        grantee_id=invalid_id,
                        access_level="viewer",
                        grant_source="conversation_access_share",
                        granted_by_user_id="x" * 256,
                    )
                ],
            )

        rows = await _conversation_grants(database, conversation_id)
        active_by_grantee = {row.grantee_id: row for row in rows if row.revoked_at is None}
        assert set(active_by_grantee) == {stale_id}
        assert active_by_grantee[stale_id].grant_source == "conversation_access_share"
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()
        await database.close()


async def test_concurrent_managed_grant_reconciliations_commit_one_complete_policy() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    conversation_id = f"conv_grant_concurrent_{suffix}"
    direct_id = f"auth0|direct-{suffix}"
    policy_a_ids = {f"auth0|a1-{suffix}", f"auth0|a2-{suffix}"}
    policy_b_ids = {f"auth0|b1-{suffix}", f"auth0|b2-{suffix}"}

    def _policy(grantee_ids: set[str]) -> list[dict[str, str]]:
        desired = [
            {
                "grantee_type": "user",
                "grantee_id": grantee_id,
                "access_level": "editor" if index == 0 else "viewer",
                "grant_source": "conversation_access_share",
            }
            for index, grantee_id in enumerate(sorted(grantee_ids))
        ]
        desired.append(
            {
                "grantee_type": "user",
                "grantee_id": direct_id,
                "access_level": "viewer",
                "grant_source": "conversation_access_share",
            }
        )
        return desired

    try:
        async with database.async_session_factory() as session:
            session.add(
                Conversation(
                    id=conversation_id, origin_type="user_chat", title="Concurrent managed grants", extra_metadata={}
                )
            )
            session.add(
                ConversationGrant(
                    id=f"cg_direct_{suffix}",
                    conversation_id=conversation_id,
                    grantee_type="user",
                    grantee_id=direct_id,
                    access_level="editor",
                    grant_source="direct_share",
                )
            )
            await session.commit()

        with patch(
            "agentflow_core.conversation_management.conversation_service.get_database",
            new=AsyncMock(return_value=database),
        ):
            await asyncio.gather(
                _sync(conversation_id, _policy(policy_a_ids)),
                _sync(conversation_id, _policy(policy_b_ids)),
            )

        rows = await _conversation_grants(database, conversation_id)
        active_rows = [row for row in rows if row.revoked_at is None]
        active_managed_ids = {row.grantee_id for row in active_rows if row.grant_source == "conversation_access_share"}
        assert active_managed_ids in (policy_a_ids, policy_b_ids)
        direct = next(row for row in active_rows if row.grantee_id == direct_id)
        assert (direct.access_level, direct.grant_source) == ("editor", "direct_share")
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()
        await database.close()
