"""Real database and HTTP contract for tenant-visible evaluation conversations."""

from datetime import datetime, timedelta
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import update

from app.endpoints import evals
from app.endpoints.shared import CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE
from framework.context.tool_context import EVALUATION_SERVICE_IDENTITY
from framework.database.base import CONVERSATION_TENANT_GRANTEE_ID, EXPERIMENT_ORIGIN_TYPE
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import Conversation
from framework.identity.principal import PrincipalRef
from framework.services.conversation_service import ConversationService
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

        expected_page_ids = [eligible[1].id, eligible[0].id]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            page = await client.get("/api/v1/evals", params={"limit": 1, "offset": 1})
            assert page.status_code == 200, page.text
            body = page.json()
            assert (body["total"], body["limit"], body["offset"], body["has_more"]) == (3, 1, 1, True)
            [item] = body["conversations"]
            assert item["id"] == expected_page_ids[0]
            assert item["owner_user_id"] == service_owner
            assert item["origin_type"] == EXPERIMENT_ORIGIN_TYPE

            last_page = await client.get("/api/v1/evals", params={"limit": 1, "offset": 2})
            assert last_page.status_code == 200, last_page.text
            last_body = last_page.json()
            assert (last_body["total"], last_body["limit"], last_body["offset"], last_body["has_more"]) == (
                3,
                1,
                2,
                False,
            )
            [last_item] = last_body["conversations"]
            assert last_item["id"] == expected_page_ids[1]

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
