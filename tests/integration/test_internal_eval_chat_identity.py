"""An internal eval follow-up must query its saved conversation as the same delegated actor."""

from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from agentflow_core.app.endpoints import execution, internal_evals
from agentflow_core.app.endpoints.principal_guards import MACHINE_EVAL_CHAT_SCOPE
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.evals.actor import principal_for_eval_environment
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_internal_fixture_followup_reuses_saved_actor_ownership(processing_tenant, monkeypatch):
    service = authenticated_principal_fixture(
        identity=PrincipalRef(provider="oidc", issuer="https://selection.test", subject="eval-client", kind="service"),
        tenant_name=processing_tenant,
        token_scopes=[MACHINE_EVAL_CHAT_SCOPE],
    )
    actor = principal_for_eval_environment(service, eval_environment="generic")
    experiment_id = str(uuid4())
    conversation = await ConversationService.create_conversation(
        owner_user_id=actor.user_id,
        title="Saved fixture conversation",
        origin_type="experiment",
        origin_id=experiment_id,
    )
    executor = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "execute_agent_chat", executor)
    app = FastAPI()
    app.include_router(execution.internal_router)
    app.dependency_overrides[execution.get_current_principal] = lambda: service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://offline.test") as client:
        response = await client.post(
            "/internal/evals/probe/chat",
            headers={"X-AgentFlow-Eval-Environment": "generic"},
            json={
                "conversation_id": conversation.id,
                "message": "Continue the saved case",
                "message_id": "followup",
                "stream": False,
            },
        )
    assert response.status_code == 200, response.text
    kwargs = executor.await_args.kwargs
    assert kwargs["evaluation"].experiment_id == experiment_id
    assert kwargs["current_user"].identity == actor.identity
    assert kwargs["current_user"].credential_identity == service.identity
