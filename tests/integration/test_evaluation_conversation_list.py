"""Real database and HTTP contract for tenant-visible evaluation conversations."""

from datetime import datetime, timedelta
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import update

from agentflow_core.app.endpoints import evals
from agentflow_core.app.endpoints.shared import CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import CONVERSATION_TENANT_GRANTEE_ID, EXPERIMENT_ORIGIN_TYPE
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import Conversation
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_evaluation_conversation_list_filters_and_paginates_real_tenant_rows(processing_tenant):
    tenant = get_current_tenant()
    user_id = canonical_test_user_id(f"eval-conversation-list-{uuid4().hex}")
    acting = {
        "principal": authenticated_principal_fixture(user_id=user_id, tenant_name=tenant),
    }
    tenant_viewer_grant = {
        "grantee_type": "tenant",
        "grantee_id": CONVERSATION_TENANT_GRANTEE_ID,
        "access_level": "viewer",
        "grant_source": CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    }
    service_owner = EVALUATION_SERVICE_IDENTITY.user_id
    created = []

    async def create_conversation(*, owner_user_id: str, origin_type: str, shared: bool = True):
        conversation = await ConversationService.create_conversation(
            owner_user_id=owner_user_id,
            title=f"Evaluation list {uuid4().hex}",
            origin_type=origin_type,
            origin_id=f"{uuid4().hex}",
            access_grants=[tenant_viewer_grant] if shared else None,
        )
        created.append(conversation)
        return conversation

    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: acting["principal"]

    try:
        eligible = [
            await create_conversation(owner_user_id=service_owner, origin_type=EXPERIMENT_ORIGIN_TYPE) for _ in range(3)
        ]
        await create_conversation(owner_user_id=user_id, origin_type=EXPERIMENT_ORIGIN_TYPE)
        await create_conversation(owner_user_id=service_owner, origin_type="user_chat")
        await create_conversation(
            owner_user_id=service_owner,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
            shared=False,
        )

        db = await get_database()
        async with db.async_session_factory() as session:
            for index, conversation in enumerate(eligible):
                await session.execute(
                    update(Conversation)
                    .where(Conversation.id == conversation.id)
                    .values(updated_at=datetime(2026, 1, 1) + timedelta(days=index))
                )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            seen, cursor = [], None
            for expected_more in (True, True, False):
                params = {"limit": 1} | ({"cursor": cursor} if cursor else {})
                page = await client.get("/api/v1/evals", params=params)
                assert page.status_code == 200, page.text
                body = page.json()
                assert (body["total"], body["limit"], body["offset"], body["has_more"]) == (3, 1, 0, expected_more)
                [item] = body["conversations"]
                assert item["owner_user_id"] == service_owner
                assert item["origin_type"] == EXPERIMENT_ORIGIN_TYPE
                seen.append(item["id"])
                cursor = body["next_cursor"]
                assert (cursor is not None) == expected_more
            # Most recently active first; each page continues after the last row by (updated_at, id).
            assert seen == [eligible[2].id, eligible[1].id, eligible[0].id]

            # Old clients' offset pages are served for one release (ES-1039), in the same order as the cursor pages.
            skipped = await client.get("/api/v1/evals", params={"limit": 1, "offset": 1})
            assert skipped.status_code == 200, skipped.text
            assert (skipped.json()["offset"], [item["id"] for item in skipped.json()["conversations"]]) == (
                1,
                [eligible[1].id],
            )

            machine_identity = PrincipalRef(
                provider="agentflow-test",
                issuer="https://identity.agentflow.test",
                subject=f"eval-list-machine-{uuid4().hex}",
                kind="service",
            )
            acting["principal"] = authenticated_principal_fixture(
                identity=machine_identity,
                credential_identity=machine_identity,
                principal_type="machine",
                tenant_name=tenant,
            )
            denied = await client.get("/api/v1/evals")
            assert denied.status_code == 403
            assert denied.json() == {"detail": "Evaluation conversations require a user principal."}
    finally:
        for conversation in created:
            await ConversationService.delete_conversation(conversation.id)
