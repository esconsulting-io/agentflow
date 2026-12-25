"""Catalog authoring uses real domain writes; only external provider probes are replaced."""

from uuid import uuid4

import pytest

from agentflow_core.app.resource_authoring import register_resource_authoring_runtime
from agentflow_core.catalog.resource_authoring import execute_resource_operation
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.exceptions import ToolError
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.tenant_model_policy import use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def author(processing_tenant, monkeypatch):
    from agentflow_core.agent_catalog import shared_registry
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
    from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules

    register_runtime_catalog_modules()
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    register_resource_authoring_runtime()
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    principal = authenticated_principal_fixture(
        user_id="resource-author", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    set_auth_principal(principal)
    return principal


@pytest.mark.parametrize("kind", ["skill", "tool", "agent", "guardrail", "artifact_type", "prompt_block"])
async def test_create_read_update_delete(author, monkeypatch, kind):
    from unittest.mock import AsyncMock

    from agentflow_core.guardrails import catalog as guardrail_catalog

    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", AsyncMock())
    name = f"author_{uuid4().hex[:12]}"
    definitions = {
        "skill": {
            "name": name.replace("_", "-"),
            "description": "Review contracts",
            "body": "Read the evidence.",
            "files": {"references/checklist.md": "Check coverage", "references/keep.md": "Keep me"},
        },
        "tool": {
            "name": name,
            "description": "Echo the value",
            "function_code": f"export function {name}(value) {{ return value; }}",
            "parameters": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
        },
        "agent": {
            "name": name,
            "description": "Review contracts",
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "knowledge_base_ids": [],
            "prompt_block_ids": [],
            "parent_ids": [],
        },
        "guardrail": {
            "name": name,
            "description": "Check claims",
            "stage": "response",
            "execution_mode": "blocking",
            "policy": "Reject unsupported claims.",
            "model": "openai/gpt-5.4-mini",
            "replacement_message": "Please provide evidence.",
        },
        "artifact_type": {
            "name": name,
            "label": "Contract review",
            "description": "Review output",
            "body": "Emit a JSON object with a summary string.",
        },
        "prompt_block": {"name": name, "body": "Use evidence.", "type": "static"},
    }
    schema = await execute_resource_operation("read", kind)
    assert "name" in schema["create_schema"]["properties"]
    created = await execute_resource_operation("create", kind, definition=definitions[kind])
    resource_id = created["result"]["id"]
    read = await execute_resource_operation("read", kind, resource_id)
    before = read["resource"]
    if kind == "agent":
        # Definition updates must reject assignment fields with actionable diagnostics, not silently ignore them.
        with pytest.raises(ToolError) as invalid:
            await execute_resource_operation(
                "update", kind, resource_id, {"expected_revision": before["revision"], "skill_ids": []}
            )
        assert invalid.value.error_type == "VALIDATION_ERROR"
        assert invalid.value.details == {"errors": [{"path": "skill_ids", "message": "Extra inputs are not permitted"}]}
        assert (await execute_resource_operation("read", kind, resource_id))["resource"]["revision"] == before[
            "revision"
        ]
    changes = {"description": "Updated review"} if kind != "guardrail" else {"policy": "Reject invented facts."}
    if "expected_revision" in read["update_schema"]["properties"]:
        changes["expected_revision"] = before["revision"]
    if kind == "skill":
        changes.update(
            files={"references/checklist.md": "Check insurance", "references/new.md": "New"},
            delete_files=["references/keep.md"],
        )
    updated = await execute_resource_operation("update", kind, resource_id, changes)
    assert updated["result"]["id"] == resource_id
    after = (await execute_resource_operation("read", kind, resource_id))["resource"]
    if kind == "skill":
        assert after["definition"]["body"] == "Read the evidence."
        assert after["definition"]["files"] == {
            "references/checklist.md": "Check insurance",
            "references/new.md": "New",
        }
    elif kind == "guardrail":
        assert after["policy"] == "Reject invented facts."
    else:
        assert after["description"] == "Updated review"
    if "expected_revision" in changes:
        with pytest.raises(ToolError) as conflict:
            await execute_resource_operation("update", kind, resource_id, changes)
        assert conflict.value.error_type == f"{kind}_revision_conflict"
    delete = {"expected_revision": after["revision"]} if kind == "prompt_block" else {}
    deleted = await execute_resource_operation("delete", kind, resource_id, delete)
    assert deleted["operation"] == "delete"
    with pytest.raises(ToolError) as missing:
        await execute_resource_operation("read", kind, resource_id)
    assert missing.value.error_type == f"{kind}_not_found"


async def test_a_member_cannot_author_skills(processing_tenant):
    register_resource_authoring_runtime()
    set_auth_principal(authenticated_principal_fixture(user_id="member", tenant_name=processing_tenant))
    for operation in ("read", "create", "update", "delete"):
        with pytest.raises(ToolError, match="Only a tenant admin can author skill resources") as failure:
            await execute_resource_operation(operation, "skill", definition={})
        assert failure.value.error_type == "FORBIDDEN"


@pytest.mark.parametrize("operation,source_type", [("refresh", "website"), ("reindex", "file")])
async def test_knowledge_base_edit_and_index_job(author, source_kb, operation, source_type):
    """Chat authoring must enqueue a real index job, not leave edited content permanently stale."""
    from agentflow_core.batch.job_store import get_status, parse_job_metadata
    from tests.fixtures.knowledge_base_rows import write_kb_row

    kb, _ = source_kb
    kb.source_type = source_type
    kb.source_paths = ["https://example.com/"] if source_type == "website" else []
    await write_kb_row(kb, processing_status="ready")
    if source_type == "file":
        from tests.integration.test_kb_source_ingestion import _failed_sources, _source

        await _failed_sources(kb, [_source(kb.id, "evidence", b"Saved source evidence")])
    edited = await execute_resource_operation("update", "knowledge_base", kb.id, {"description": "Edited evidence"})
    assert edited["result"]["description"] == "Edited evidence"

    for invalid in ({"index_operation": None}, {"index_operation": operation, "description": "Must not save"}):
        with pytest.raises(ToolError) as rejected:
            await execute_resource_operation("update", "knowledge_base", kb.id, invalid)
        assert rejected.value.error_type == "VALIDATION_ERROR"
    saved = (await execute_resource_operation("read", "knowledge_base", kb.id))["resource"]
    assert saved["description"] == "Edited evidence"

    receipt = await execute_resource_operation("update", "knowledge_base", kb.id, {"index_operation": operation})
    assert receipt["resource_id"] == kb.id
    result = receipt["result"]
    assert result["kb_id"] == kb.id
    assert result["status"] == "queued"
    job = await get_status(result["job_id"])
    assert job["created_by_user_id"] == author.user_id
    metadata = parse_job_metadata(job)
    assert metadata["operation"] == f"kb_{operation}"
    assert "tenant_id" not in metadata
    assert metadata["config"]["kb_id"] == kb.id
    repeated = await execute_resource_operation("update", "knowledge_base", kb.id, {"index_operation": operation})
    assert repeated["result"]["job_id"] == result["job_id"]


async def test_admin_assigns_and_reads_kb_outside_executing_agents_retrieval_selection(
    author, source_kb, processing_tool_catalog, monkeypatch
):
    """A newly authored KB can be assigned through approval without first granting it to the authoring agent."""
    from agentflow_core.bundled.tools.settings.edit_settings import edit_settings
    from agentflow_core.bundled.tools.settings.read_settings import read_settings
    from agentflow_core.context.tool_context import get_knowledge_bases, set_knowledge_bases
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.database.connection import get_database
    from agentflow_core.execution.runtime_context import RuntimeContext
    from agentflow_core.models.approval_models import ApprovalDecisionOutcome, ApprovalStatus
    from agentflow_core.models.executable import EventType
    from agentflow_core.tools import executable_approval
    from agentflow_core.tools.approval_manager import get_approval_manager
    from agentflow_core.tools.runtime_context import build_tool_runtime_context
    from tests.fixtures.principals import set_full_context_fixture

    kb, _ = source_kb
    created = await execute_resource_operation(
        "create",
        "agent",
        definition={
            "name": f"KBAssignment{uuid4().hex[:12]}",
            "description": "Knowledge-base assignment integration test",
            "knowledge_base_ids": [],
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "prompt_block_ids": [],
            "parent_ids": [],
        },
    )
    agent_id = created["resource_id"]
    set_full_context_fixture(
        None, author.tenant_name, author.user_id, agent_id=agent_id, is_tenant_admin=True, auth_principal=author
    )
    set_knowledge_bases([])
    conversation = await ConversationService.create_conversation(owner_user_id=author.user_id)
    runtime = build_tool_runtime_context(
        call_id=f"call_{uuid4().hex}",
        tenant_id=author.tenant_name,
        user_id=author.user_id,
        agent_id=agent_id,
        conversation_id=conversation.id,
        request_context=RuntimeContext(
            memory_enabled=False,
            interactive_client=True,
            knowledge_bases=[],
            budget_context=author.runtime_budget_context,
        ),
    )
    monkeypatch.setattr(executable_approval, "approval_can_reach_approver", lambda **_: True)
    events = []
    async for event in edit_settings.get().run(
        {"scope": "agent", "agent_id": agent_id, "changes": [{"path": "resources.knowledgeBaseIds", "value": [kb.id]}]},
        runtime=runtime,
    ):
        events.append(event)
        if event.type == EventType.APPROVAL_REQUIRED:
            assert (
                await get_approval_manager().respond_to_approval(
                    event.content["id"], ApprovalStatus.APPROVED, author.user_id
                )
                == ApprovalDecisionOutcome.APPLIED
            )
    assert [event.content for event in events if event.type == EventType.ERROR] == []
    assert [event.type for event in events].count(EventType.APPROVAL_REQUIRED) == 1
    assert [event.type for event in events].count(EventType.END) == 1
    assert await AgentAssignmentStore(await get_database()).get_knowledge_bases(agent_id) == [kb.id]
    read = await read_settings.func(
        scope="agent", agent_id=agent_id, paths=["resources.knowledgeBaseIds"], runtime=runtime
    )
    assert [value.model_dump() for value in read.values] == [{"path": "resources.knowledgeBaseIds", "value": [kb.id]}]
    assert get_knowledge_bases() == []


async def test_a_member_authors_only_tools_and_agents_and_changes_only_their_own(author) -> None:
    """Fails when a member's resource author is refused agent creation, may author an admin-only kind, or changes an
    agent another user created (route dependencies do not run for resource tools)."""
    await execute_resource_operation("read", "tool")
    admins_agent = await execute_resource_operation(
        "create",
        "agent",
        definition={
            "name": f"AdminAuthored{uuid4().hex[:12]}",
            "description": "Created by an admin",
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "knowledge_base_ids": [],
            "prompt_block_ids": [],
            "parent_ids": [],
        },
    )
    member = authenticated_principal_fixture(user_id="resource-member", tenant_name=author.tenant_name)
    set_auth_principal(member)
    created = await execute_resource_operation(
        "create",
        "agent",
        definition={
            "name": f"MemberAuthored{uuid4().hex[:12]}",
            "description": "Created by a member",
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "knowledge_base_ids": [],
            "prompt_block_ids": [],
            "parent_ids": [],
        },
    )
    assert created["result"]["created_by_user_id"] == member.user_id
    await execute_resource_operation("delete", "agent", created["resource_id"])
    with pytest.raises(ToolError) as refused_kind:
        await execute_resource_operation("read", "skill")
    assert refused_kind.value.error_type == "FORBIDDEN"
    with pytest.raises(ToolError) as refused_agent:
        await execute_resource_operation("delete", "agent", admins_agent["resource_id"])
    assert refused_agent.value.error_type == "agent_configuration_forbidden"
    runtime = authenticated_principal_fixture(
        user_id="resource-member", tenant_name=author.tenant_name, token_use="runtime_session"
    )
    set_auth_principal(runtime)
    with pytest.raises(ToolError) as refused_session:
        await execute_resource_operation("read", "agent")
    assert refused_session.value.error_type == "FORBIDDEN"
