"""Exact Prompt Builder endpoint and wire-contract tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

from fastapi import Request
from pydantic import ValidationError
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import agent_assignment_routes, prompts as prompts_endpoint
from agentflow_core.app.endpoints.shared import (
    AgentPromptBlocksUpdateRequest,
    ProspectiveSystemPromptPreviewRequest,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_context import AgentInvocationMode
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.prompts.prompt_config_service import PromptConfigRevisionConflict
from tests.fixtures.settings import user_settings_fixture
from tests.utils.principal_fakes import principal_namespace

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
        resolve_selected_tool_names=Mock(return_value=set()),
    )


def _principal() -> SimpleNamespace:
    return principal_namespace(
        user_id="admin-1",
        tenant_name="tenant-a",
        principal_kind="human",
    )


def _scoped_principal() -> SimpleNamespace:
    return principal_namespace(
        user_id="admin-1",
        tenant_name="tenant-a",
        principal_kind="human",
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


def _request(**updates: object) -> AgentPromptBlocksUpdateRequest:
    payload: dict[str, object] = {
        "prompt_block_ids": ["role", "context"],
        "expected_revision": 3,
        "expected_catalog_revision": CATALOG_REVISION,
        "block_mutations": [],
    }
    payload.update(updates)
    return AgentPromptBlocksUpdateRequest.model_validate(payload)


class _TenantDatabase:
    """Tenant database holding one active agent, its saved composition row and no agent-owned prompt block rows."""

    def __init__(self, saved_row: object = None) -> None:
        self.saved_row = saved_row
        # Created by the previewing user, who may therefore change it.
        self.get_agent = AsyncMock(
            return_value=SimpleNamespace(name="PromptAgent", is_active=True, created_by_user_id="admin-1")
        )

    async def get_prompt_config(self, _agent_id: str, _user_id: None, *, session: object = None) -> object:
        return self.saved_row

    async def list_prompt_blocks(self, *, owner_agent_id: str, session: object = None) -> list[object]:
        return []


def _use_tenant_database(monkeypatch: pytest.MonkeyPatch, database: _TenantDatabase, agent: SimpleNamespace) -> None:
    """Serve ``database`` to the endpoint; its agent row is catalogued as ``agent``."""

    @asynccontextmanager
    async def read_session(_db: object, *, agent_id: str, session: object | None = None) -> AsyncIterator[object]:
        yield object() if session is None else session

    monkeypatch.setattr(prompts_endpoint, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(prompts_endpoint, "PromptStore", lambda db: db)
    monkeypatch.setattr(agent_assignment_routes, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(prompts_endpoint, "agent_metadata_read_session", read_session)
    monkeypatch.setattr(prompts_endpoint, "agent_catalog_entry", lambda _config: agent)


def _forbid_prompt_rendering(monkeypatch: pytest.MonkeyPatch, reason: str) -> Mock:
    """Fail the test if the preview starts rendering: binding the request's tool context is its first step."""
    bind = Mock(side_effect=AssertionError(reason))
    monkeypatch.setattr(prompts_endpoint, "set_resolved_request_tool_context", bind)
    return bind


def test_prompt_builder_routes_have_unique_method_path_signatures() -> None:
    signatures: list[tuple[str, str]] = []
    for route in prompts_endpoint.router.routes:
        path = getattr(route, "path", "")
        if "prompt-blocks" not in path and not path.endswith("/preview"):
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

    assert request.prompt_block_ids == ["role", "context"]
    assert [mutation.action for mutation in request.block_mutations] == ["update", "reset"]

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AgentPromptBlocksUpdateRequest.model_validate(
            {
                "prompt_block_ids": [],
                "static_block_ids": ["role"],
                "dynamic_block_ids": ["context"],
            }
        )


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"prompt_block_ids": ["role", "role"]}, "duplicate prompt_block_ids"),
        ({"block_ids": ["role"]}, "Extra inputs are not permitted"),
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


def _saved_state(**runtime_overrides: object) -> SimpleNamespace:
    runtime = {
        "block_ids": ["role"],
        "custom_instructions": None,
        "last_updated": "2026-07-13T12:00:00+00:00",
        "configuration_source": "user",
        "revision": 3,
    } | runtime_overrides
    return SimpleNamespace(
        get_tenant_prompt_config=AsyncMock(),
        to_runtime_config=Mock(return_value=runtime),
    )


@pytest.mark.parametrize(
    ("runtime", "code"),
    [
        ({"block_ids": ["role", "deleted-db-block"]}, "prompt_configuration_invalid"),
        ({"custom_instructions": "Legacy"}, "prompt_builder_virtual_custom_instructions_unsupported"),
    ],
)
async def test_agent_prompt_blocks_fail_loudly_on_unusable_saved_composition(
    monkeypatch: pytest.MonkeyPatch, runtime: dict[str, object], code: str
) -> None:
    monkeypatch.setattr("agentflow_core.app.endpoints.agent_assignment_routes.AgentDefinitionStore", lambda db: db)
    catalog = [
        SimpleNamespace(
            id="role",
            slot_id="agent_instructions:0",
            category="core",
            capabilities=SimpleNamespace(can_remove=True),
            available=True,
        )
    ]
    _use_tenant_database(
        monkeypatch,
        _TenantDatabase(saved_row=SimpleNamespace(custom_instructions=runtime.get("custom_instructions"))),
        _agent(),
    )
    monkeypatch.setattr(prompts_endpoint, "load_agent_prompt_block_catalog", AsyncMock(return_value=catalog))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=_saved_state(**runtime)))

    with pytest.raises(ApiError) as exc_info:
        await prompts_endpoint._load_agent_prompt_blocks("agent-1", _principal())

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == code


async def test_save_rejects_stale_catalog_before_preview_or_write(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SimpleNamespace(
        preview_tenant_prompt_state=AsyncMock(),
        get_tenant_prompt_config=AsyncMock(),
        publish_tenant_prompt_config=AsyncMock(),
    )
    monkeypatch.setattr(prompts_endpoint, "load_agent_prompt_block_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: "b" * 64)
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))

    with pytest.raises(ApiError) as exc_info:
        await prompts_endpoint._publish_prompt_blocks(
            "agent-1",
            "PromptAgent",
            _request(expected_catalog_revision=CATALOG_REVISION),
            _principal(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "prompt_catalog_revision_conflict"
    assert exc_info.value.details == {"catalog_revision": "b" * 64}
    service.preview_tenant_prompt_state.assert_not_awaited()
    service.publish_tenant_prompt_config.assert_not_awaited()


async def test_save_maps_atomic_resource_cas_conflict_to_structured_409(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SimpleNamespace(
        preview_tenant_prompt_state=AsyncMock(return_value=({"block_ids": [], "custom_instructions": None}, [])),
        get_tenant_prompt_config=AsyncMock(return_value=None),
        publish_tenant_prompt_config=AsyncMock(side_effect=PromptConfigRevisionConflict(7, resource_id="role")),
    )
    monkeypatch.setattr(prompts_endpoint, "load_agent_prompt_block_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)
    monkeypatch.setattr(prompts_endpoint, "project_prompt_block_ids", lambda *_args: [])
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))

    with pytest.raises(ApiError) as exc_info:
        await prompts_endpoint._publish_prompt_blocks(
            "agent-1",
            "PromptAgent",
            _request(prompt_block_ids=[]),
            _principal(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "prompt_config_revision_conflict"
    assert exc_info.value.details == {
        "resource_id": "role",
        "current_revision": 7,
        "last_updated": None,
        "updated_by": None,
    }


async def test_save_maps_reset_of_baseline_less_block_to_422(monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch.setattr(prompts_endpoint, "load_agent_prompt_block_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))

    with pytest.raises(ApiError) as exc_info:
        await prompts_endpoint._publish_prompt_blocks(
            "agent-1",
            "PromptAgent",
            _request(
                prompt_block_ids=["tenant_playbook"],
                block_mutations=[{"action": "reset", "block_id": "tenant_playbook", "expected_revision": 2}],
            ),
            _principal(),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "prompt_composition_invalid"
    assert "tenant_playbook" in str(exc_info.value.details)
    service.publish_tenant_prompt_config.assert_not_awaited()


async def test_root_full_preview_wrapper_uses_selected_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agentflow_core.app.endpoints.agent_assignment_routes.AgentDefinitionStore", lambda db: db)
    rendered = ApiError(418, ErrorCode.PROMPT_PREVIEW_FAILED, "Preview reached the selected agent.")
    agent = _agent()
    agent.config = SimpleNamespace(memory_policy=MemoryPolicy())
    agent.resolve_turn_tools = AsyncMock(side_effect=rendered)
    database = _TenantDatabase()
    _use_tenant_database(monkeypatch, database, _agent(name="CatalogAgent"))
    get_agent_by_id = AsyncMock(return_value=agent)
    monkeypatch.setattr(prompts_endpoint, "get_agent_by_id", get_agent_by_id)
    monkeypatch.setattr(prompts_endpoint, "load_user_settings", AsyncMock(return_value=user_settings_fixture()))
    monkeypatch.setattr(prompts_endpoint, "bind_knowledge_base_scope_authority", AsyncMock())
    monkeypatch.setattr(prompts_endpoint, "resolve_requested_agent_knowledge_base_scope", AsyncMock(return_value=None))
    monkeypatch.setattr(
        prompts_endpoint,
        "get_settings_service",
        AsyncMock(return_value=SimpleNamespace(resolve_user_timezone=AsyncMock(return_value="UTC"))),
    )

    with pytest.raises(ApiError) as exc_info:
        await prompts_endpoint.preview_agent_prompt(
            "route-agent",
            SystemPromptPreviewRequest(message="Preview"),
            http_request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            current_user=_principal(),
            credentials=None,
        )

    # The route id authorizes and selects the agent, and the preview renders that agent's catalogs.
    assert exc_info.value is rendered
    database.get_agent.assert_awaited_once_with("route-agent", session=None)
    get_agent_by_id.assert_awaited_once_with("route-agent")
    agent.resolve_turn_tools.assert_awaited_once()


async def test_prospective_preview_rejects_kb_outside_signed_scope_before_render_or_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(prompts_endpoint, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(prompts_endpoint.ToolService, "list_tools_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "load_user_settings", AsyncMock(return_value=user_settings_fixture()))
    monkeypatch.setattr(
        prompts_endpoint,
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBaseCatalogEntry(id=kb_id, name="Denied", description=None)]),
    )
    monkeypatch.setattr(prompts_endpoint, "visible_knowledge_base_ids", AsyncMock(return_value=[]))
    preview = _forbid_prompt_rendering(monkeypatch, "denied KB must not reach prompt rendering or search")
    request = ProspectiveSystemPromptPreviewRequest(
        name="Draft agent",
        description="Draft",
        voice="default",
        style="default",
        verbosity="medium",
        knowledge_base_ids=[kb_id],
        invocation_mode=AgentInvocationMode.DIRECT,
        prompt_config={"prompt_block_ids": [], "block_mutations": []},
    )

    with pytest.raises(ApiError) as exc_info:
        await prompts_endpoint.preview_prospective_agent_prompt(
            request,
            http_request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            current_user=_scoped_principal(),
            credentials=None,
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "prompt_preview_invalid"
    assert exc_info.value.message == f"Selected knowledge base ids are unavailable: {kb_id}."
    preview.assert_not_called()


async def test_prospective_preview_rejects_kb_disabled_by_signed_runtime_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = str(uuid.uuid4())
    monkeypatch.setattr(prompts_endpoint, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(prompts_endpoint.ToolService, "list_tools_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "load_user_settings", AsyncMock(return_value=user_settings_fixture()))
    monkeypatch.setattr(
        prompts_endpoint,
        "list_knowledge_bases",
        AsyncMock(return_value=[KnowledgeBaseCatalogEntry(id=kb_id, name="Runtime denied", description=None)]),
    )
    monkeypatch.setattr(prompts_endpoint, "visible_knowledge_base_ids", AsyncMock(return_value=[kb_id]))
    monkeypatch.setattr(prompts_endpoint, "runtime_resource_is_enabled", lambda *_args, **_kwargs: False)
    preview = _forbid_prompt_rendering(monkeypatch, "runtime-denied KB must not reach prompt rendering or search")

    with pytest.raises(ApiError) as exc_info:
        await prompts_endpoint.preview_prospective_agent_prompt(
            ProspectiveSystemPromptPreviewRequest(
                name="Draft agent",
                description="Draft",
                voice="default",
                style="default",
                verbosity="medium",
                knowledge_base_ids=[kb_id],
                invocation_mode=AgentInvocationMode.DIRECT,
                prompt_config={"prompt_block_ids": [], "block_mutations": []},
            ),
            http_request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
            current_user=_scoped_principal(),
            credentials=None,
        )

    assert exc_info.value.status_code == 422
    preview.assert_not_called()
