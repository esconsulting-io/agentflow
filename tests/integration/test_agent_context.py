"""``GET /agents/{agent_id}/context`` against a real tenant database and a real chat turn."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app import agent_chat_execution
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agent_context, agents as agents_endpoint, skills as skills_endpoint
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.app.eval_improvement import API_PREFIX
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.bundled.agents.eval_improver_agent import EVAL_IMPROVER_AGENT_ID
from agentflow_core.context.tool_context import get_conversation_id
from agentflow_core.database.lease_accounting import request_lease_accounting
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.provider_model_listing import install_provider_model_listing
from tests.integration.test_eval_improver_chat import evaluated_agent, improvement, improver  # noqa: F401
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]


class TurnCapture(MockLLMService):
    """The provider boundary: keeps the messages, tools and conversation id of every request and answers "4"."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[list[dict], list[dict] | None, str | None]] = []

    async def create_chat_completion(self, messages, model, temperature=None, **kwargs):
        self.requests.append((messages, kwargs.get("tools"), get_conversation_id()))
        return await super().create_chat_completion(messages, model, temperature, **kwargs)

    def _get_intelligent_response(self, messages, tools):  # noqa: ARG002
        return "4", None


@asynccontextmanager
async def api(principal: AuthenticatedPrincipal) -> AsyncIterator[AsyncClient]:
    application = FastAPI()
    application.add_exception_handler(ApiError, api_error_handler)
    for endpoint in (agent_context, agents_endpoint, skills_endpoint):
        application.include_router(endpoint.router, prefix=API_PREFIX)
    application.dependency_overrides[get_current_principal] = lambda: principal
    application.dependency_overrides[get_current_user] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        yield client


async def test_context_is_the_system_prompt_and_tools_a_turn_sends(improver):  # noqa: F811
    """Fails if the context's system blocks, joined, differ from the system message of a real chat turn, or its tools
    from the function definitions that turn sends."""
    agent_id = await evaluated_agent(improver, tools=("list_models",))
    async with api(improver) as client:
        response = await client.get(f"{API_PREFIX}/agents/{agent_id}/context")
    assert response.status_code == 200, response.text
    context = response.json()

    llm = TurnCapture()
    ServiceRegistry.register("llm_service", llm)
    await agent_chat_execution.execute_agent_chat(
        request=BaseAgentRequest(
            message="Hi", message_id=f"message_{uuid4().hex}", stream=False, origin_type="user_chat"
        ),
        id=agent_id,
        current_user=improver,
        credentials=None,
    )
    messages, tools, conversation_id = next(request for request in llm.requests if request[1])
    assert conversation_id is not None

    system = "\n\n".join(block["text"] for block in context["prompt"]["blocks"] if block["placement"] == "system")
    assert system.replace("{conversation_id}", conversation_id) == messages[0]["content"]
    assert [
        {
            "type": "function",
            "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]},
        }
        for t in context["tools"]
    ] == tools
    models_tool = next(tool for tool in context["tools"] if tool["name"] == "list_models")
    assert models_tool["assignment"] is not None and models_tool["route"] == f"{API_PREFIX}/tools/{models_tool['id']}"
    conversation_blocks = [block for block in context["prompt"]["blocks"] if "{conversation_id}" in block["text"]]
    assert conversation_blocks and all(block["varies"] == "request" for block in conversation_blocks)
    assert context["model"]["llm"]["model"] == "openai/gpt-5.4-mini"
    assert context["revisions"]["agent"] >= 1 and context["revisions"]["prompt_config"] >= 1


async def test_the_improver_receives_exactly_its_tools_and_prompt_blocks(improver):  # noqa: F811
    """Fails if a tool or prompt block reaches the eval improver's turn, or leaves it, without changing this list."""
    async with api(improver) as client:
        response = await client.get(f"{API_PREFIX}/agents/{EVAL_IMPROVER_AGENT_ID}/context")
    assert response.status_code == 200, response.text
    context = response.json()

    assert sorted(tool["name"] for tool in context["tools"]) == [
        "agentflow_get",
        "agentflow_get_table",
        "apply_configuration",
        "get_cached_result",
        "get_mention_context",
        "inspect_evaluation",
        "launch_eval_run",
        "load_artifact_spec",
        "load_skill",
        "message_agent",
        "prepare_judge_evaluation",
        "python_analysis",
        "read_artifact",
        "read_conversation",
        "replay_eval_run",
        "rollback_configuration",
        "search_current_conversation",
        "update_artifact",
        "wait_for_eval_run",
    ]
    assert [block["name"] for block in context["prompt"]["blocks"]] == [
        "soul",
        "eval_improver_role",
        "role",
        "constitution",
        "execution_protocol",
        "communication",
        "answer_format",
        "data_provenance",
        "tool_guidance",
        "cached_results",
        "ui_core",
        "direct_invocation",
        "available_artifacts",
        "available_skills",
        "current_user",
        "eval_improver_routes",
        "response_preferences",
    ]


async def test_available_lists_what_the_agent_lacks_and_the_caller_can_use(improver, monkeypatch):  # noqa: F811
    """Fails if an assigned skill or tool is offered as available, or a skill disabled in the workspace is offered."""
    agent_id = await evaluated_agent(improver, tools=("list_models",))
    install_provider_model_listing(monkeypatch, {"openai": {"gpt-5.4-mini"}, "anthropic": set()})
    async with api(improver) as client:
        created = {}
        for label in ("assigned", "offered", "disabled"):
            skill = await client.post(
                f"{API_PREFIX}/skills",
                json={
                    "name": f"{label}-{uuid4().hex[:8]}",
                    "description": f"The {label} skill. It adds numbers.",
                    "body": "Add.",
                },
            )
            assert skill.status_code == 201, skill.text
            created[label] = skill.json()["id"]
        assigned = await client.put(f"{API_PREFIX}/agents/{agent_id}/skills/{created['assigned']}")
        disabled = await client.patch(f"{API_PREFIX}/skills/{created['disabled']}", json={"available": False})
        assert (assigned.status_code, disabled.status_code) == (200, 200), (assigned.text, disabled.text)
        response = await client.get(f"{API_PREFIX}/agents/{agent_id}/context")
    assert response.status_code == 200, response.text
    context = response.json()

    assert [skill["id"] for skill in context["skills"]] == [created["assigned"]]
    assert context["available"]["skills"]["route"] == f"{API_PREFIX}/skills/{{id}}"
    available_skills = {item["id"]: item for item in context["available"]["skills"]["items"]}
    assert created["offered"] in available_skills
    assert created["assigned"] not in available_skills and created["disabled"] not in available_skills
    assert available_skills[created["offered"]] == {
        "id": created["offered"],
        "title": available_skills[created["offered"]]["title"],
        "description": "The offered skill.",
    }
    assigned_tool_ids = {tool["id"] for tool in context["tools"] if tool["assignment"] is not None}
    assert assigned_tool_ids and not assigned_tool_ids & {item["id"] for item in context["available"]["tools"]["items"]}
    rendered = {block["name"] for block in context["prompt"]["blocks"]}
    assert not rendered & {item["id"] for item in context["available"]["prompt_blocks"]["items"]}
    models = {model["id"]: model for model in context["available"]["models"]["items"]}
    reasoning = ("reasoning_efforts", "default_reasoning_effort", "reasoning_can_be_disabled")
    assert [models["openai/gpt-5.4-mini"][key] for key in reasoning] == [
        ["none", "low", "medium", "high", "xhigh"],
        "low",
        True,
    ]
    assert "openai/gpt-5.5-pro" not in models


async def test_context_uses_accessible_model_when_workspace_default_is_unavailable(improver, monkeypatch):  # noqa: F811
    """A default that the project cannot use must not appear as the effective setup or an alternative."""
    listing = install_provider_model_listing(monkeypatch, {"openai": {"gpt-5.4-mini"}, "anthropic": set()})
    agent_id = await evaluated_agent(improver, llm_config={"model": "openai/gpt-5.5-pro"})
    async with api(improver) as client:
        response = await client.get(f"{API_PREFIX}/agents/{agent_id}/context")
    assert response.status_code == 200, response.text
    context = response.json()
    assert context["model"]["llm"]["model"] == "openai/gpt-5.4-mini"
    assert listing.calls["openai"] == 1


async def read_counting_checkouts(client: AsyncClient, agent_id: str) -> tuple[dict, int]:
    """The context, read warm, and the tenant connection checkouts that read took."""
    assert (await client.get(f"{API_PREFIX}/agents/{agent_id}/context")).status_code == 200
    with request_lease_accounting() as leases:
        response = await client.get(f"{API_PREFIX}/agents/{agent_id}/context")
    assert response.status_code == 200, response.text
    return response.json(), leases.total


async def test_context_takes_the_same_few_checkouts_however_many_resources_exist(improver):  # noqa: F811
    """Fails if reading the context takes more than one workspace session plus the reads a turn's preparation makes,
    or if its checkouts grow with the number of assigned and available resources."""
    agent_id = await evaluated_agent(improver, tools=("list_models",))
    async with api(improver) as client:
        before, small = await read_counting_checkouts(client, agent_id)
        for index in range(4):
            skill = await client.post(
                f"{API_PREFIX}/skills",
                json={"name": f"grown-{index}-{uuid4().hex[:8]}", "description": "A skill.", "body": "Add."},
            )
            assert skill.status_code == 201, skill.text
            if index % 2 == 0:
                assigned = await client.put(f"{API_PREFIX}/agents/{agent_id}/skills/{skill.json()['id']}")
                assert assigned.status_code == 200, assigned.text
        after, grown = await read_counting_checkouts(client, agent_id)

    assert len(after["skills"]) == len(before["skills"]) + 2
    assert len(after["available"]["skills"]["items"]) == len(before["available"]["skills"]["items"]) + 2
    # One session for the configuration, assignments and catalogs; one for integration readiness; and the agent
    # build, resource catalog, prompt configs, prompt blocks and core memory reads a turn's preparation also makes.
    assert small == grown == 7
