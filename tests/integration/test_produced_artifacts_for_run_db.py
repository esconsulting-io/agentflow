"""Integration tests for run-scoped produced-artifact discovery.

Exercises the real PostgreSQL filter behind
``ArtifactService.produced_artifacts_for_run``: only artifacts created or
updated by one of a run's agent calls are returned, internal types are
excluded, and artifacts from other runs in the same conversation are ignored.
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import delete

from framework.database.connection import parse_database_url
from framework.database.migration_models import ArtifactInstance, Conversation
from framework.database.postgresql import PostgreSQLDatabase
from framework.models.approval_models import ApprovalStatus
from framework.services.artifact_service import (
    APPROVAL_ARTIFACT_TYPE,
    artifact_creator_part_id,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def _make_database() -> PostgreSQLDatabase:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    return database


async def test_filters_to_run_calls_and_excludes_internal_and_other_runs() -> None:
    database = await _make_database()
    # Keep short: artifact_instances.id is String(36) and the longest prefix
    # below ("art_internal_") leaves only 23 characters for the suffix.
    suffix = uuid4().hex[:16]
    conversation_id = f"test_produced_{suffix}"
    root_call_id = f"call_root_{suffix}"
    sub_call_id = f"call_sub_{suffix}"
    other_call_id = f"call_other_{suffix}"

    root_part = artifact_creator_part_id(root_call_id)
    sub_part = artifact_creator_part_id(sub_call_id)
    other_part = artifact_creator_part_id(other_call_id)

    try:
        async with database.async_session_factory() as session:
            session.add(Conversation(id=conversation_id, title="produced test", extra_metadata={}))
            session.add_all(
                [
                    ArtifactInstance(
                        id=f"art_root_{suffix}",
                        conversation_id=conversation_id,
                        artifact_type="draft_email",
                        content={"subject": "From root call"},
                        created_by_part_id=root_part,
                    ),
                    ArtifactInstance(
                        id=f"art_sub_{suffix}",
                        conversation_id=conversation_id,
                        artifact_type="draft_plan",
                        content={"title": "From sub-agent call"},
                        created_by_part_id=sub_part,
                    ),
                    # Created by another run, then updated by this run's root call: counts.
                    ArtifactInstance(
                        id=f"art_updated_{suffix}",
                        conversation_id=conversation_id,
                        artifact_type="draft_email",
                        content={"subject": "Updated by this run"},
                        created_by_part_id=other_part,
                        updated_by_part_id=root_part,
                    ),
                    # Internal type produced by this run: excluded.
                    ArtifactInstance(
                        id=f"art_internal_{suffix}",
                        conversation_id=conversation_id,
                        artifact_type=APPROVAL_ARTIFACT_TYPE,
                        content={
                            "tool_id": "tool_produced_artifacts_fixture",
                            "tool_name": "fixture_requires_approval",
                            "arguments": {"record_id": suffix},
                            "description": "Internal approval fixture",
                            "user_id": "auth0|produced-artifacts-fixture",
                            "agent_name": "MainAgent",
                            "call_id": root_call_id,
                            "session_id": None,
                            "timestamp": "2026-06-17T00:00:00+00:00",
                            "timeout_seconds": 300,
                            "expires_at": "2026-06-17T00:05:00+00:00",
                        },
                        state={"status": ApprovalStatus.PENDING.value},
                        created_by_part_id=root_part,
                    ),
                    # Same conversation, different run only: excluded.
                    ArtifactInstance(
                        id=f"art_other_{suffix}",
                        conversation_id=conversation_id,
                        artifact_type="draft_email",
                        content={"subject": "Other run"},
                        created_by_part_id=other_part,
                    ),
                ]
            )
            await session.commit()

        found = await database.get_artifacts_by_creator_part_ids(
            conversation_id,
            [root_part, sub_part],
            exclude_artifact_types=(APPROVAL_ARTIFACT_TYPE,),
        )

        assert {a.id for a in found} == {
            f"art_root_{suffix}",
            f"art_sub_{suffix}",
            f"art_updated_{suffix}",
        }
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(ArtifactInstance).where(ArtifactInstance.conversation_id == conversation_id))
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.commit()


async def test_empty_part_ids_returns_empty() -> None:
    database = await _make_database()
    conversation_id = f"test_produced_empty_{uuid4().hex}"
    found = await database.get_artifacts_by_creator_part_ids(conversation_id, [])
    assert found == []
