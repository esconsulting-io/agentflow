"""Exact Prompt Builder endpoint and wire-contract tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

from fastapi import HTTPException, Request
from pydantic import ValidationError
import pytest

from app.endpoints import prompts as prompts_endpoint
from app.endpoints.shared import (
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    ProspectiveSystemPromptPreviewRequest,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
)
from framework.execution.runtime_context import AgentInvocationMode
from framework.knowledge_bases import KnowledgeBase
from framework.models.enums import ExecutionType
from framework.services.prompt_config_service import PromptConfigRevisionConflict

pytestmark = [pytest.mark.mock_only, pytest.mark.smoke, pytest.mark.sub_agents, pytest.mark.unit]

CATALOG_REVISION = "a" * 64


def _agent(
    *,
    name: str = "PromptAgent",
    agent_id: str = "agent-1",
    role: ExecutionType = ExecutionType.AGENT,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        role=role,
        _db_agent_id=agent_id,
        config=SimpleNamespace(retrieval_mode="both"),
        resolve_selected_tool_names=Mock(return_value=set()),
    )


def _principal() -> SimpleNamespace:
    return SimpleNamespace(
        user_id="admin-1",
        tenant_name="tenant-a",
        principal_type="user",
    )


def _scoped_principal() -> SimpleNamespace:
    return SimpleNamespace(
        user_id="admin-1",
        tenant_name="tenant-a",
        principal_type="user",
        runtime_provider="external",
        runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        runtime_effective_config={},
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )


def _request(**updates: object) -> PromptConfigurationRequest:
    payload: dict[str, object] = {
        "block_ids": ["role", "context"],
        "expected_revision": 3,
        "expected_catalog_revision": CATALOG_REVISION,
        "block_mutations": [],
    }
    payload.update(updates)
    return PromptConfigurationRequest.model_validate(payload)


def test_prompt_builder_routes_have_unique_method_path_signatures() -> None:
    signatures: list[tuple[str, str]] = []
    for route in prompts_endpoint.router.routes:
        path = getattr(route, "path", "")
        if "/prompts/" not in path and not path.endswith("/prompts/config"):
            continue
        signatures.extend((method, path) for method in sorted(getattr(route, "methods", set())))

    assert len(signatures) == len(set(signatures))


def test_prompt_configuration_request_is_one_ordered_strict_contract() -> None:
    request = _request(
        block_mutations=[
            {
                "action": "update",
                "block_id": "role",
                "expected_revision": 2,
                "body": "Edited role",
            },
            {"action": "reset", "block_id": "context", "expected_revision": 4},
        ]
    )

    assert request.block_ids == ["role", "context"]
    assert [mutation.action for mutation in request.block_mutations] == ["update", "reset"]

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PromptConfigurationRequest.model_validate(
            {
                "block_ids": [],
                "static_block_ids": ["role"],
                "dynamic_block_ids": ["context"],
            }
        )


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"block_ids": ["role", "role"]}, "duplicate block_ids value"),
        ({"custom_instructions": "Legacy instructions"}, "Extra inputs are not permitted"),
        ({"expected_revision": True}, "valid integer"),
        ({"expected_catalog_revision": "not-a-sha"}, "at least 64 characters"),
        (
            {
                "block_mutations": [
                    {"action": "reset", "block_id": "role", "expected_revision": 1},
                    {"action": "reset", "block_id": "role", "expected_revision": 2},
                ]
            },
            "duplicate block ids",
        ),
        (
            {"block_mutations": [{"action": "reset", "block_id": "role"}]},
            "Field required",
        ),
        (
            {
                "block_mutations": [
                    {
                        "action": "update",
                        "block_id": "role",
                        "body": "Role",
                        "scope": "turn",
                        "message": "system",
                    }
                ]
            },
            "message must be 'user' when scope is 'turn'",
        ),
    ],
)
def test_prompt_configuration_request_rejects_malformed_authoring_contract(
    updates: dict[str, object],
    message: str,
) -> None:
    with pytest.raises(ValidationError, match=message):
        _request(**updates)


def test_full_preview_wire_requires_rendered_blocks_and_nests_draft_mutations() -> None:
    request = SystemPromptPreviewRequest(
        message="Preview this",
        prompt_config=_request(
            block_mutations=[
                {
                    "action": "update",
                    "block_id": "role",
                    "expected_revision": 2,
                    "body": "Draft role",
                }
            ]
        ),
    )
    assert request.prompt_config is not None
    assert request.prompt_config.block_mutations[0].block_id == "role"

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        SystemPromptPreviewRequest.model_validate(
            {
                "message": "Preview",
                "block_mutations": [{"action": "reset", "block_id": "role", "expected_revision": 1}],
            }
        )

    with pytest.raises(ValidationError, match="rendered_blocks"):
        SystemPromptPreviewResponse.model_validate({"system_prompt": "system", "messages": [], "tokens_estimated": 1})


def test_prompt_configuration_response_requires_effective_projection_and_catalog_revision() -> None:
    response = PromptConfigurationResponse(
        agent_name="PromptAgent",
        block_ids=["role"],
        effective_block_ids=["locked", "role"],
        scope="tenant_default",
        configuration_source="user",
        revision=3,
        last_updated="2026-07-13T12:00:00+00:00",
        catalog_revision=CATALOG_REVISION,
    )
    assert response.effective_block_ids == ["locked", "role"]

    with pytest.raises(ValidationError, match="catalog_revision"):
        PromptConfigurationResponse.model_validate(
            {
                "agent_name": "PromptAgent",
                "block_ids": [],
                "effective_block_ids": [],
                "scope": "defaults",
                "configuration_source": "system",
            }
        )


def test_saved_config_fails_loudly_on_dangling_reference() -> None:
    catalog = [
        SimpleNamespace(
            id="role",
            slot_id="agent_instructions:0",
            capabilities=SimpleNamespace(can_remove=True),
            enabled=True,
        )
    ]

    with pytest.raises(HTTPException) as exc_info:
        prompts_endpoint._reconcile_saved_prompt_config(
            {
                "block_ids": ["role", "deleted-db-block"],
                "last_updated": "2026-07-13T12:00:00+00:00",
                "configuration_source": "user",
                "revision": 3,
            },
            catalog=catalog,
        )

    assert exc_info.value.status_code == 409
    assert "unavailable" in exc_info.value.detail["error"]


@pytest.mark.asyncio
async def test_load_config_rejects_legacy_virtual_custom_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(custom_instructions="Legacy", block_ids=["role"])
    service = SimpleNamespace(
        get_tenant_prompt_config=AsyncMock(return_value=row),
        to_runtime_config=Mock(
            return_value={
                "block_ids": ["role"],
                "custom_instructions": "Legacy",
                "last_updated": "2026-07-13T12:00:00+00:00",
                "configuration_source": "user",
                "revision": 3,
            }
        ),
    )
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))
    monkeypatch.setattr(prompts_endpoint, "_load_prompt_block_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(prompts_endpoint, "_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)

    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint._load_config("agent-1", "PromptAgent")

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "prompt_builder_virtual_custom_instructions_unsupported"


@pytest.mark.asyncio
async def test_save_rejects_stale_catalog_before_preview_or_write(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SimpleNamespace(
        preview_tenant_prompt_state=AsyncMock(),
        get_tenant_prompt_config=AsyncMock(),
        publish_tenant_prompt_config=AsyncMock(),
    )
    monkeypatch.setattr(prompts_endpoint, "_load_prompt_block_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(prompts_endpoint, "_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: "b" * 64)
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))

    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint._save_and_persist(
            "agent-1",
            "PromptAgent",
            _request(expected_catalog_revision=CATALOG_REVISION),
            _principal(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "code": "prompt_catalog_revision_conflict",
        "message": "Prompt catalog revision conflict",
        "catalog_revision": "b" * 64,
    }
    service.preview_tenant_prompt_state.assert_not_awaited()
    service.publish_tenant_prompt_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_maps_atomic_resource_cas_conflict_to_structured_409(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SimpleNamespace(
        preview_tenant_prompt_state=AsyncMock(return_value=({"block_ids": [], "custom_instructions": None}, [])),
        get_tenant_prompt_config=AsyncMock(return_value=None),
        publish_tenant_prompt_config=AsyncMock(side_effect=PromptConfigRevisionConflict(7, resource_id="role")),
    )
    monkeypatch.setattr(prompts_endpoint, "_load_prompt_block_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(prompts_endpoint, "_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)
    monkeypatch.setattr(prompts_endpoint, "project_prompt_block_ids", lambda *_args: [])
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))

    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint._save_and_persist(
            "agent-1",
            "PromptAgent",
            _request(block_ids=[]),
            _principal(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "code": "prompt_config_revision_conflict",
        "message": "Prompt configuration revision conflict",
        "resource_id": "role",
        "current_revision": 7,
        "last_updated": None,
        "updated_by": None,
    }


@pytest.mark.asyncio
async def test_save_maps_reset_of_baseline_less_block_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """A queued reset that removes a baseline-less agent-owned block leaves
    block_ids selecting an id absent from the projected catalog — a client
    composition error, never a 500."""
    service = SimpleNamespace(
        preview_tenant_prompt_state=AsyncMock(
            return_value=({"block_ids": ["tenant_playbook"], "custom_instructions": None}, [])
        ),
        get_tenant_prompt_config=AsyncMock(return_value=None),
        publish_tenant_prompt_config=AsyncMock(),
    )
    monkeypatch.setattr(prompts_endpoint, "_load_prompt_block_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(prompts_endpoint, "_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))

    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint._save_and_persist(
            "agent-1",
            "PromptAgent",
            _request(
                block_ids=["tenant_playbook"],
                block_mutations=[{"action": "reset", "block_id": "tenant_playbook", "expected_revision": 2}],
            ),
            _principal(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["message"] == "Invalid prompt composition"
    assert "tenant_playbook" in exc_info.value.detail["error"]
    service.publish_tenant_prompt_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_root_full_preview_wrapper_uses_selected_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _agent()
    expected = SystemPromptPreviewResponse(
        system_prompt="System",
        messages=[{"role": "system", "content": "System"}],
        tokens_estimated=2,
        assigned_blocks=[{"block_id": "role", "label": "Role"}],
        rendered_blocks=[{"block_id": "role", "body": "Role"}],
        invocation_mode="direct",
        unavailable_sections=[],
    )
    preview = AsyncMock(return_value=expected)
    monkeypatch.setattr(prompts_endpoint, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(prompts_endpoint, "get_active_agent_catalog_entry", AsyncMock(return_value=agent))
    monkeypatch.setattr(prompts_endpoint, "_preview_system_prompt_for_agent", preview)

    result = await prompts_endpoint.preview_system_prompt(
        SystemPromptPreviewRequest(message="Preview"),
        id="route-agent",
        current_user=_principal(),
        credentials=None,
    )

    assert result == expected
    preview.assert_awaited_once()
    assert preview.await_args.kwargs["agent"] is agent
    assert preview.await_args.kwargs["id"] == "route-agent"


@pytest.mark.asyncio
async def test_prospective_preview_rejects_kb_outside_signed_scope_before_render_or_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(prompts_endpoint, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(prompts_endpoint, "expand_required_tool_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint.ToolService, "list_tools_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        prompts_endpoint,
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBase(id=kb_id, name="Denied", description=None)]),
    )
    monkeypatch.setattr(prompts_endpoint, "visible_knowledge_base_ids", AsyncMock(return_value=[]))
    preview = AsyncMock(side_effect=AssertionError("denied KB must not reach prompt rendering or search"))
    monkeypatch.setattr(prompts_endpoint, "_preview_system_prompt_for_agent", preview)
    request = ProspectiveSystemPromptPreviewRequest(
        name="Draft agent",
        description="Draft",
        voice="default",
        style="default",
        verbosity="medium",
        kb_ids=[kb_id],
        invocation_mode=AgentInvocationMode.DIRECT,
        prompt_config={"block_ids": [], "block_mutations": []},
    )

    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint.preview_prospective_system_prompt(
            request,
            http_request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            current_user=_scoped_principal(),
            credentials=None,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == f"Selected knowledge base ids are unavailable: {kb_id}"
    preview.assert_not_awaited()


@pytest.mark.asyncio
async def test_prospective_preview_rejects_kb_disabled_by_signed_runtime_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(prompts_endpoint, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(prompts_endpoint, "expand_required_tool_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint.ToolService, "list_tools_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        prompts_endpoint,
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBase(id=kb_id, name="Runtime denied", description=None)]),
    )
    monkeypatch.setattr(prompts_endpoint, "visible_knowledge_base_ids", AsyncMock(return_value=[kb_id]))
    monkeypatch.setattr(prompts_endpoint, "runtime_resource_is_enabled", lambda *_args, **_kwargs: False)
    preview = AsyncMock(side_effect=AssertionError("runtime-denied KB must not reach prompt rendering or search"))
    monkeypatch.setattr(prompts_endpoint, "_preview_system_prompt_for_agent", preview)

    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint.preview_prospective_system_prompt(
            ProspectiveSystemPromptPreviewRequest(
                name="Draft agent",
                description="Draft",
                voice="default",
                style="default",
                verbosity="medium",
                kb_ids=[kb_id],
                invocation_mode=AgentInvocationMode.DIRECT,
                prompt_config={"block_ids": [], "block_mutations": []},
            ),
            http_request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            current_user=_scoped_principal(),
            credentials=None,
        )

    assert exc_info.value.status_code == 400
    preview.assert_not_awaited()


@pytest.mark.asyncio
async def test_subagent_full_preview_wrapper_uses_canonical_selected_subagent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _agent(name="Parent", agent_id="parent-1")
    subagent = _agent(
        name="SameName",
        agent_id="subagent-canonical-2",
        role=ExecutionType.SUB_AGENT,
    )
    expected = SystemPromptPreviewResponse(
        system_prompt="Sub system",
        messages=[{"role": "system", "content": "Sub system"}],
        tokens_estimated=3,
        assigned_blocks=[{"block_id": "role", "label": "Role"}],
        rendered_blocks=[{"block_id": "role", "body": "Sub role"}],
        invocation_mode="direct",
        unavailable_sections=[],
    )
    preview = AsyncMock(return_value=expected)
    monkeypatch.setattr(prompts_endpoint, "get_agent_by_id", AsyncMock(return_value=parent))
    monkeypatch.setattr(prompts_endpoint, "get_active_agent_catalog_entry", AsyncMock(return_value=parent))
    monkeypatch.setattr(prompts_endpoint, "require_sub_agent", AsyncMock(return_value=subagent))
    monkeypatch.setattr(prompts_endpoint, "_preview_system_prompt_for_agent", preview)

    result = await prompts_endpoint.preview_subagent_system_prompt(
        SystemPromptPreviewRequest(message="Preview"),
        id="parent-route",
        subagent_id="subagent-route-2",
        current_user=_principal(),
        credentials=None,
    )

    assert result == expected
    preview.assert_awaited_once()
    assert preview.await_args.kwargs["agent"] is subagent
    assert preview.await_args.kwargs["id"] == "subagent-route-2"
