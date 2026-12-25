"""Conversation state and review reads shared by the guardrail integration suites.

Every helper writes through the production conversation services or reads through the production conversation
routes; the tests own the conversations they create on the session PostgreSQL tenant.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
import os
from typing import Any
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from agentflow_core.app.endpoints import conversations as conversation_endpoints
from agentflow_core.app.endpoints.chat_message_persistence import reserve_seq_and_persist_user_message
from agentflow_core.bootstrap.tenant_bootstrap import _sync_guardrail_catalog
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.database.migration_models import ConversationPart
from tests.fixtures.principals import authenticated_principal_fixture


@asynccontextmanager
async def bound_session_tenant() -> AsyncIterator[str]:
    """Bind the pytest session's migrated tenant for one test, its guardrail catalog resolved under its own policy.

    Tenant bootstrap writes each built-in guardrail's default model from the model policy in force when it runs.
    The session tenant is shared, and its first bootstrap may run inside an earlier test that stands in a narrower or
    wider model policy, leaving a default model this tenant cannot run. Converging the catalog again here makes
    these suites independent of which test bootstrapped the tenant first.
    """
    name = os.environ["TENANT"]
    set_current_tenant(name)
    await close_database()
    await _sync_guardrail_catalog(await get_database(), name)
    try:
        yield name
    finally:
        await close_database()
        set_current_tenant(None)


async def persist_user_message(conversation_id: str, content: str) -> tuple[str, int]:
    """Persist a visible user message the way the chat route does; returns its id and seq."""
    message_id = f"msg_{uuid.uuid4().hex[:12]}"
    await reserve_seq_and_persist_user_message(
        conversation_id=conversation_id,
        message_id=message_id,
        content=content,
        log_label="guardrail integration test",
    )
    part = await ConversationService.get_conversation_part(message_id)
    assert part is not None
    return message_id, part.seq


async def persist_answer_parts(
    conversation_id: str,
    root_call_id: str,
    segments: Sequence[tuple[int, str]],
    *,
    parent_call_id: str | None = None,
    completed_metadata: dict[str, Any] | None = None,
) -> list[str]:
    """Write root answer segments as ``(seq, content)`` rows inside the user message's reserved seq block.

    The segments are still streaming unless ``completed_metadata`` is given, which marks them completed with it.
    """
    ids = [f"seg_{uuid.uuid4().hex[:12]}" for _ in segments]
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        for part_id, (seq, content) in zip(ids, segments, strict=True):
            session.add(
                ConversationPart(
                    id=part_id,
                    conversation_id=conversation_id,
                    part_type=AGENT_TEXT_PART_TYPE,
                    seq=seq,
                    content=content,
                    call_id=root_call_id,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    status="streaming" if completed_metadata is None else "completed",
                    display_metadata={},
                    extra_metadata=(
                        {"stream_state": "streaming"}
                        if completed_metadata is None
                        else {"stream_state": "completed", "final_response": True, **completed_metadata}
                    ),
                )
            )
    return ids


async def conversation_versions(conversation_id: str) -> tuple[int, int]:
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text("SELECT replay_version, structural_version FROM conversations WHERE id = :id"),
                {"id": conversation_id},
            )
        ).one()
    return int(row.replay_version), int(row.structural_version)


async def root_answer_rows(conversation_id: str, root_call_id: str) -> list[ConversationPart]:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            ConversationPart.__table__.select()
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.root_call_id == root_call_id,
                ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
            )
            .order_by(ConversationPart.seq)
        )
        return list(result.all())


def _conversation_app(tenant: str, owner_user_id: str) -> FastAPI:
    app = FastAPI()
    app.include_router(conversation_endpoints.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=tenant)
    app.dependency_overrides[conversation_endpoints.get_current_principal] = lambda: principal
    return app


async def conversation_messages(tenant: str, owner_user_id: str, conversation_id: str) -> list[dict[str, Any]]:
    """``GET /conversations/{id}/messages`` as the owner."""
    transport = ASGITransport(app=_conversation_app(tenant, owner_user_id))
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"/api/v1/conversations/{conversation_id}/messages")
    assert response.status_code == 200, response.text
    return response.json()["messages"]


async def conversation_timeline(tenant: str, owner_user_id: str, conversation_id: str) -> list[dict[str, Any]]:
    """``GET /conversations/{id}/timeline`` messages as the owner."""
    transport = ASGITransport(app=_conversation_app(tenant, owner_user_id))
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"/api/v1/conversations/{conversation_id}/timeline")
    assert response.status_code == 200, response.text
    return response.json()["messages"]
