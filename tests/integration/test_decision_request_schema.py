"""Persisted inbox states must be unambiguous even across deployments."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentflow_core.database.connection import get_async_session, tenant_context
from agentflow_core.utils.principal_ref import canonical_principal_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_inbox_grant_cannot_become_a_partial_agent_grant(disposable_processing_tenant: str) -> None:
    async with tenant_context(disposable_processing_tenant), get_async_session() as session:
        grant_id = str(uuid4())
        await session.execute(
            text("""
                INSERT INTO agent_mcp_grants
                    (id, resource_kind, user_id, user_permissions, client_id, redirect_uri, scope)
                VALUES (:id, 'inbox', :owner, '[]', 'calendar', 'https://example.org/login', 'inbox')
            """),
            {"id": grant_id, "owner": str(uuid4())},
        )
        with pytest.raises(IntegrityError, match="check_agent_mcp_grants_resource"):
            await session.execute(
                text("UPDATE agent_mcp_grants SET public_id = :public_id WHERE id = :id"),
                {"id": grant_id, "public_id": "agx_" + uuid4().hex[:22]},
            )
        await session.rollback()


async def test_answered_request_requires_answers_even_with_a_responder(disposable_processing_tenant: str) -> None:
    async with tenant_context(disposable_processing_tenant), get_async_session() as session:
        decision_id = str(uuid4())
        owner = canonical_principal_id(
            provider="oidc", issuer="https://example.org", subject=uuid4().hex * 6, kind="human"
        )
        await session.execute(
            text("""
                INSERT INTO decision_requests (id, user_id, title, source, questions, idempotency_key, request_hash)
                VALUES (:id, :owner, 'Proceed?', 'Calendar', '[{"id":"choice"}]', :key, :digest)
            """),
            {"id": decision_id, "owner": owner, "key": uuid4().hex, "digest": uuid4().hex * 2},
        )
        with pytest.raises(IntegrityError, match="check_decision_requests_outcome"):
            await session.execute(
                text("""
                    UPDATE decision_requests SET status='answered', closed_at=now(), responder=user_id,
                    answered_via='rest'
                    WHERE id = :id
                """),
                {"id": decision_id},
            )
        await session.rollback()
