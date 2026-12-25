"""Ownership validation outages are safe HTTP failures before follow-up work."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agent_assignment_routes, agents, prompt_blocks, prompts
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.database.prompt_block_ownership import PromptBlockOwnershipError
from agentflow_core.plugins.contracts import PluginProviderUnavailableError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]


@asynccontextmanager
async def _no_op_transaction():
    """A fake session's ``begin()``: the owned transaction write_scope opens."""
    yield


@pytest.mark.parametrize("seam", ["library", "publication", "agent-creation"])
@pytest.mark.parametrize("unavailable", [False, True])
async def test_prompt_ownership_failure_has_safe_http_response(
    monkeypatch: pytest.MonkeyPatch, caplog, seam: str, unavailable: bool
) -> None:
    monkeypatch.setattr("agentflow_core.app.endpoints.agent_assignment_routes.AgentDefinitionStore", lambda db: db)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|prompt-guard"),
        tenant_name="scope_guard",
        token_scopes=("agentflow:admin",),
    )
    error_type = PluginProviderUnavailableError if unavailable else PromptBlockOwnershipError
    write = AsyncMock(side_effect=error_type("private-provider-token"))
    followup = AsyncMock(side_effect=AssertionError("No audit or hydration after rejection"))

    @asynccontextmanager
    async def session_factory():
        yield SimpleNamespace(commit=AsyncMock(), begin=_no_op_transaction)

    agent_id = str(uuid.uuid4())
    database = SimpleNamespace(
        get_prompt_block=AsyncMock(return_value=None),
        create_prompt_block=write,
        async_session_factory=session_factory,
        get_agent=AsyncMock(return_value=SimpleNamespace(name="Guard", is_active=True, created_by_user_id=None)),
    )
    monkeypatch.setattr(prompt_blocks, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(prompt_blocks, "PromptStore", lambda db: db)
    monkeypatch.setattr(prompt_blocks, "record_catalog_mutation", followup)
    monkeypatch.setattr(prompt_blocks, "invalidate_prompt_block_cache", Mock())
    service = SimpleNamespace(
        preview_tenant_prompt_state=AsyncMock(return_value=({"block_ids": [], "custom_instructions": None}, [])),
        get_tenant_prompt_config=AsyncMock(return_value=None),
        publish_tenant_prompt_config=write,
    )
    monkeypatch.setattr(prompts, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(agent_assignment_routes, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(
        prompts,
        "agent_catalog_entry",
        Mock(
            return_value=SimpleNamespace(
                name="Guard", role="sub_agent", _db_agent_id=agent_id, config=SimpleNamespace(id=agent_id)
            )
        ),
    )
    monkeypatch.setattr(prompts, "load_agent_prompt_block_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts, "prompt_catalog_revision", lambda _catalog: "a" * 64)
    monkeypatch.setattr(prompts, "get_prompt_config_service", AsyncMock(return_value=service))
    # The post-publish re-read opens this session first; a rejected publish never reaches it.
    prompt_state_read = Mock(side_effect=AssertionError("No prompt hydration after rejection"))
    monkeypatch.setattr(prompts, "agent_metadata_read_session", prompt_state_read)
    monkeypatch.setattr(agents, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(agents.AgentConfigurationService, "create_agent", write)
    monkeypatch.setattr(agents, "knowledge_base_assignment_authorizer", AsyncMock(return_value=None))
    monkeypatch.setattr(agents, "list_mention_types", AsyncMock(return_value=[]))
    monkeypatch.setattr(agents, "invalidate_runtime_caches_after_commit", followup)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for router in (agents.router, prompt_blocks.router, prompts.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    method, path, body = "POST", "/api/v1/prompt-blocks", {"name": f"guard_{uuid.uuid4().hex}", "body": "Instructions"}
    if seam == "publication":
        method, path, body = (
            "PUT",
            f"/api/v1/agents/{agent_id}/prompt-blocks",
            {
                "prompt_block_ids": [],
                "expected_revision": 1,
                "expected_catalog_revision": "a" * 64,
                "block_mutations": [],
            },
        )
    elif seam == "agent-creation":
        path, body = (
            "/api/v1/agents",
            {
                "name": f"Guard{uuid.uuid4().hex}",
                "description": "Owned agent",
                **{
                    field: []
                    for field in (
                        "parent_ids",
                        "tool_ids",
                        "skill_ids",
                        "artifact_type_ids",
                        "knowledge_base_ids",
                        "guardrail_ids",
                        "prompt_block_ids",
                        "mention_type_ids",
                    )
                },
            },
        )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, json=body)
    assert response.status_code == (503 if unavailable else 422), response.text
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "prompt_block_scope_unavailable" if unavailable else "prompt_block_scope_invalid",
        "message": "Prompt-block ownership validation is temporarily unavailable."
        if unavailable
        else "Prompt-block ownership scope is unavailable.",
        "details": None,
        "detail": "Prompt-block ownership validation is temporarily unavailable."
        if unavailable
        else "Prompt-block ownership scope is unavailable.",
    }
    write.assert_awaited_once()
    followup.assert_not_awaited()
    prompt_state_read.assert_not_called()
    assert "private-provider-token" not in caplog.text
