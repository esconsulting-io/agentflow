"""Normal chat delegates authoring with isolated catalogs and real approval/persistence boundaries."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import agent_start_service
from app.endpoints.detached_stream import agent_turn_http_response
from app.endpoints.shared import BaseAgentRequest
from app.resource_authoring import register_resource_authoring_runtime
from framework.agents import shared_registry
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.identity import AGENTFLOW_DESIGNER_ID
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.models.approval_models import ApprovalStatus
from framework.services import ServiceRegistry, executable_approval
from framework.services.approval_manager import get_approval_manager
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.guardrail_chat import root_answers
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]
AUTHOR_TOOLS = {"read_resource", "create_resource", "update_resource", "delete_resource"}


class AuthoringLLM(MockLLMService):
    def __init__(self, definition, *, resource_id=None):
        super().__init__()
        self.definition = definition
        self.resource_id = resource_id
        self.root_messages = []
        self.root_turns = 0
        self.child_turns = 0
        self.root_catalogs = []
        self.child_catalogs = []

    async def create_chat_completion(self, *args, **kwargs):
        kwargs.setdefault("temperature", 0.0)
        return await super().create_chat_completion(*args, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        if not tools:
            return "Resource authoring", None
        names = {tool["function"]["name"] for tool in tools}
        if "create_resource" in names:
            self.child_catalogs.append(names)
            steps = [
                ("load_skill", {"skill_name": "resource-authoring"}),
                (
                    "read_resource",
                    {"resource_type": "skill", **({"resource_id": self.resource_id} if self.resource_id else {})},
                ),
                (
                    "update_resource",
                    {"resource_type": "skill", "resource_id": self.resource_id, "changes": self.definition},
                )
                if self.resource_id
                else ("create_resource", {"resource_type": "skill", "definition": self.definition}),
            ]
            if self.child_turns == 1:
                results = [m for m in messages if m.get("role") == "tool"]
                assert "# Resource authoring" in str(results[-1]["content"]), results[-1]
            step = self.child_turns
            self.child_turns += 1
            if step >= len(steps):
                return "Authoring operation finished.", None
            name, arguments = steps[step]
        else:
            self.root_catalogs.append(names)
            self.root_messages.append(str(messages))
            self.root_turns += 1
            if self.root_turns > 1:
                return "Review result returned.", None
            assert "ResourceAuthorAgent" in names
            name = "ResourceAuthorAgent"
            arguments = {"message": "Create the requested contract review skill.", "blocking": True}
        return None, [
            SimpleNamespace(
                id=f"call_{uuid4().hex}", function=SimpleNamespace(name=name, arguments=json.dumps(arguments))
            )
        ]


@pytest.mark.parametrize(
    "approved,editing,entry",
    [
        (True, False, "chat"),
        (False, False, "chat"),
        (True, True, "chat"),
        (True, False, "settings"),
        (True, False, "designer"),
    ],
)
async def test_normal_chat_authoring_approval_and_catalog_isolation(
    processing_tenant, monkeypatch, approved, editing, entry
):
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    register_runtime_catalog_modules()
    register_resource_authoring_runtime()
    db = await get_database()
    await bootstrap_tenant(db)
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"author-{uuid4().hex}"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    definition = {
        "name": f"contract-{uuid4().hex[:12]}",
        "description": "Review vendor contracts",
        "body": "Read references/checklist.md.",
        "files": {"references/checklist.md": "Check insurance."},
    }
    resource_id = None
    if editing:
        from framework.context.tool_context import set_auth_principal
        from framework.services.resource_authoring import execute_resource_operation

        set_auth_principal(principal)
        original = {**definition, "files": {"references/keep.md": "Unchanged", "references/checklist.md": "Old"}}
        created = await execute_resource_operation("create", "skill", definition=original)
        resource_id = created["result"]["id"]
        definition = {
            "expected_revision": created["result"]["revision"],
            "files": {"references/checklist.md": "Check insurance."},
        }
    llm = AuthoringLLM(definition, resource_id=resource_id)
    ServiceRegistry.register("llm_service", llm)
    manager = get_approval_manager()
    register = manager.register_pending_request
    reviewed = []

    async def user_response(request, *, escalate_on_timeout=False):
        future = await register(request, escalate_on_timeout=escalate_on_timeout)
        reviewed.append(request.arguments)
        await manager.respond_to_approval(
            request.id, ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED, principal.user_id
        )
        return future

    # The user and provider are the only scripted actors; approval persistence and dispatch stay real.
    monkeypatch.setattr(manager, "register_pending_request", user_response)
    monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
    agent_name = {"chat": "MainAgent", "settings": "ResourceAuthorAgent", "designer": "AgentflowDesigner"}[entry]
    agent = await db.get_agent_by_name(agent_name)
    assert agent is not None and agent.id is not None
    await agent_start_service.execute_agent_chat(
        request=BaseAgentRequest(
            message="Create a vendor contract review skill with an insurance checklist.",
            message_id=f"message_{uuid4().hex}",
            stream=False,
            origin_type="user_chat",
            origin_metadata={"surface": "skills_settings"} if entry == "settings" else None,
        ),
        id=agent.id,
        current_user=principal,
        credentials=None,
        delivery=agent_turn_http_response,
    )
    expected = (
        {"resource_type": "skill", "resource_id": resource_id, "changes": definition}
        if editing
        else {"resource_type": "skill", "definition": definition}
    )
    assert reviewed == [expected]
    assert llm.child_catalogs
    assert bool(llm.root_catalogs) == (entry == "chat")
    assert all(not AUTHOR_TOOLS.intersection(catalog) for catalog in llm.root_catalogs)
    assert all(catalog >= AUTHOR_TOOLS | {"read_settings", "edit_settings"} for catalog in llm.child_catalogs)
    from framework.skills import list_skills

    assert all("# Resource authoring" not in text for text in llm.root_messages)
    if editing:
        from framework.services.resource_authoring import execute_resource_operation

        saved = (await execute_resource_operation("read", "skill", resource_id))["resource"]
        assert saved["definition"]["body"] == "Read references/checklist.md."
        assert saved["definition"]["files"] == {
            "references/checklist.md": "Check insurance.",
            "references/keep.md": "Unchanged",
        }
        return
    rows = await list_skills(db=db, names=[definition["name"]])
    assert len(rows) == (1 if approved else 0)


async def test_member_can_chat_with_designer_without_admin_catalog_tools(processing_tenant, monkeypatch):
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"designer-member-{uuid4().hex}"),
        tenant_name=processing_tenant,
    )

    offered_tools: set[str] = set()

    class MemberLLM(MockLLMService):
        def _get_intelligent_response(self, messages, tools):
            offered_tools.update(tool["function"]["name"] for tool in tools)
            return "Start with the agent’s intended audience.", None

    ServiceRegistry.register("llm_service", MemberLLM())
    response = await agent_start_service.execute_agent_chat(
        request=BaseAgentRequest(
            message="How do I design a support agent?",
            message_id=f"message_{uuid4().hex}",
            stream=False,
            origin_type="user_chat",
            origin_metadata={"surface": "standalone_chat"},
        ),
        id=AGENTFLOW_DESIGNER_ID,
        current_user=principal,
        credentials=None,
        delivery=agent_turn_http_response,
    )
    assert "load_skill" in offered_tools
    assert offered_tools.isdisjoint(AUTHOR_TOOLS), offered_tools & AUTHOR_TOOLS
    conversation_id = response["conversation_id"]
    assert [content for content, _ in await root_answers(conversation_id)] == [
        "Start with the agent’s intended audience."
    ]
    conversation = await db.get_conversation(conversation_id)
    assert conversation is not None and conversation.agent_id == AGENTFLOW_DESIGNER_ID
