"""Opt-in editor turns through the actual author catalog, provider and persisted drafts."""

import pytest

from agentflow_core.app.resource_authoring import register_resource_authoring_runtime
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.guardrails import llm_evaluator
from agentflow_core.llm.litellm_service import LiteLLMService
from tests.fixtures.guardrail_chat import ChatHarness
from tests.integration.test_agent_definition_history import history_api  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.real_api,
    pytest.mark.usefixtures("funded_processing_tenant"),
]


@pytest.mark.parametrize(
    ("surface", "draft", "message"),
    [
        (
            "skills_settings",
            "draft_skill",
            "Create a skill called meeting-notes to summarize meeting transcripts "
            "into decisions and next steps. No tools needed.",
        ),
        (
            "tools_settings",
            "draft_tool",
            "Create a tool named double_number that doubles a numeric input called value "
            "and returns the result. No network or credentials.",
        ),
        (
            "artifacts_settings",
            "draft_artifact_renderer",
            "Design a reusable artifact type.\nName: Project brief\n"
            "Description: Show the project name, owner and next step.\nInclude representative example content.",
        ),
    ],
)
async def test_editor_drafts_without_registration(history_api, monkeypatch, surface, draft, message):  # noqa: F811
    register_resource_authoring_runtime()
    _, owner, _ = history_api
    author = await AgentDefinitionStore(await get_database()).get_agent_by_name("ResourceAuthorAgent")
    harness = ChatHarness(monkeypatch, LiteLLMService(), llm_evaluator.call_guardrail_model)
    harness.principal = owner
    metadata: dict = {"surface": surface}
    if surface == "artifacts_settings":
        metadata["custom_artifact_authoring"] = {
            "available": True,
            "label": "Project brief",
            "description": "Show the project name, owner and next step.",
        }
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, agent_id=author.id, origin_metadata=metadata
    )
    stream = await harness.stream(author.id, message, conversation_id=conversation.id, model="openai/gpt-5.4-mini")
    parts = await ConversationService.get_conversation_parts(conversation.id, limit=None)
    calls = [part.tool_name for part in parts if part.tool_name]
    assert not {"create_resource", "update_resource", "delete_resource"}.intersection(calls)
    saved = await ArtifactService.get_artifacts_by_conversation(conversation.id)
    assert [item.artifact_type for item in saved] == [draft], calls
    assert saved[0].id in stream
