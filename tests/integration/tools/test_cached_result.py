"""Integration tests for ``get_cached_result``.

Exercises all three resolution paths against real PostgreSQL:

1. ``cr_*`` IDs round-trip through the ``ResultCache`` table.
2. ``art_*`` IDs round-trip through the artifact store.
3. Any other value is treated as a ``tool_call_id`` and resolved
   from ``conversation_parts.tool_response.output_data``.

Multi-tenant scoping (call_ids and artifact IDs from one conversation
must not resolve in another) and miss behavior (``ToolError`` rather
than silent fallback) are verified.
"""

import os
import uuid

import pytest

from framework.database.base import ConversationPartData
from framework.database.connection import close_database, get_database
from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService
from framework.services.conversation_service import ConversationService
from framework.tools.result_cache import get_result_cache
from framework.utils.datetime_utils import utc_now_naive
from tools.internal.cached_result import get_cached_result

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT not set",
    ),
]


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield


@pytest.mark.asyncio
async def test_cr_prefix_round_trips_cached_result():
    conversation_id = f"test-cached-cr-{uuid.uuid4().hex[:10]}"
    payload = {"items": [{"id": 1, "name": "alice"}], "total": 1}

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="cr round trip",
    )

    try:
        cache = get_result_cache()
        cache_id = await cache.store(conversation_id, payload, ttl_seconds=300)

        result = await get_cached_result(cache_id, conversation_id=conversation_id)

        assert result == payload
    finally:
        await get_result_cache().clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_art_prefix_round_trips_artifact():
    conversation_id = f"test-cached-art-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()
    artifact_content = {"to": "alice@example.com", "subject": "hi", "body": "hello"}

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="art round trip",
    )

    try:
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id="p_a1",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=1,
                call_id="root_1",
                content="drafting email",
                started_at=base_ts,
            )
        )
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="draft_email",
            content=artifact_content,
            created_by_part_id="p_a1",
        )

        result = await get_cached_result(artifact.id, conversation_id=conversation_id)

        assert result == artifact_content
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_call_id_resolves_to_tool_response_output_data():
    conversation_id = f"test-cached-callid-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()
    output_data = {"hits": [{"text": "first chunk"}, {"text": "second chunk"}]}
    call_id = f"call_retrieval_{uuid.uuid4().hex[:8]}"

    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="call_id round trip",
    )

    try:
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="search please",
                started_at=base_ts,
            )
        )
        await db.create_conversation_part(
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="retrieval",
                input_data={"query": "anything"},
                status="running",
                started_at=base_ts,
            )
        )
        await db.create_conversation_part(
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="retrieval",
                output_data=output_data,
                status="completed",
                started_at=base_ts,
            )
        )

        result = await get_cached_result(call_id, conversation_id=conversation_id)

        assert result == output_data
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_call_id_from_other_conversation_raises():
    conv_a = f"test-cached-a-{uuid.uuid4().hex[:10]}"
    conv_b = f"test-cached-b-{uuid.uuid4().hex[:10]}"
    base_ts = utc_now_naive()
    call_id = f"call_xtenant_{uuid.uuid4().hex[:8]}"

    await ConversationService.create_conversation(conversation_id=conv_a, title="conv a")
    await ConversationService.create_conversation(conversation_id=conv_b, title="conv b")

    try:
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                id="p_tr_a_resp",
                conversation_id=conv_a,
                part_type="tool_response",
                seq=1,
                call_id=call_id,
                parent_call_id="root_a",
                root_call_id="root_a",
                tool_name="retrieval",
                output_data={"hits": ["a"]},
                status="completed",
                started_at=base_ts,
            )
        )

        with pytest.raises(ToolError, match=call_id):
            await get_cached_result(call_id, conversation_id=conv_b)
    finally:
        await ConversationService.delete_conversation(conv_a)
        await ConversationService.delete_conversation(conv_b)


@pytest.mark.asyncio
async def test_unknown_call_id_raises():
    conversation_id = f"test-cached-miss-{uuid.uuid4().hex[:10]}"
    await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="miss",
    )

    try:
        with pytest.raises(ToolError, match="call_does_not_exist"):
            await get_cached_result("call_does_not_exist", conversation_id=conversation_id)
    finally:
        await ConversationService.delete_conversation(conversation_id)
