"""Exact Prompt Builder endpoint and wire-contract tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints import prompts as prompts_endpoint
from app.endpoints.shared import (
    PromptConfigurationRequest,
    PromptConfigurationResponse,
    SystemPromptPreviewRequest,
    SystemPromptPreviewResponse,
)
from framework.models.enums import ExecutionType
from framework.services.prompt_config_service import PromptConfigRevisionConflict

pytestmark = [pytest.mark.mock_only, pytest.mark.smoke, pytest.mark.sub_agents, pytest.mark.unit]

CATALOG_REVISION = "a" * 64


def _agent(
    *,
    name: str = "PromptAgent",
    agent_id: str = "agent-1",
    role: ExecutionType = ExecutionType.AGENT,
    authority: str = "blocks",
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        role=role,
        _db_agent_id=agent_id,
        config=SimpleNamespace(prompt_authority=authority, system_prompt=None, custom_instructions=None),
        resolve_selected_tool_names=Mock(return_value=set()),
    )


def _principal() -> SimpleNamespace:
    return SimpleNamespace(
        user_id="admin-1",
        tenant_name="tenant-a",
        principal_type="user",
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
        configuration_source="tenant_custom",
        revision=3,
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
                "configuration_source": "builtin_default",
            }
        )


@pytest.mark.asyncio
async def test_legacy_authority_returns_structured_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeConfigService:
        async def get_tenant_prompt_config(self, *, agent_id: str) -> None:
            return None

    async def fake_get_config_service() -> _FakeConfigService:
        return _FakeConfigService()

    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", fake_get_config_service)
    with pytest.raises(HTTPException) as exc_info:
        await prompts_endpoint._require_blocks_prompt_authority(_agent(authority="legacy"), "agent-1")

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "code": "prompt_builder_legacy_authority",
        "message": "Prompt Builder is unavailable until this agent's legacy prompt is imported.",
        "prompt_authority": "legacy",
        "legacy_fields": {"system_prompt": False, "custom_instructions": False},
        "import": {
            "method": "POST",
            "path": "/api/v1/agent/{id}/prompts/import-legacy",
            "preview_path": "/api/v1/agent/{id}/prompts/import-legacy/status",
        },
    }


@pytest.mark.asyncio
async def test_blocks_authority_passes_gate() -> None:
    await prompts_endpoint._require_blocks_prompt_authority(_agent(authority="blocks"), "agent-1")


def test_default_config_is_configurable_only_in_canonical_cross_lane_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = [
        SimpleNamespace(id="editable-static", enabled=True, capabilities=SimpleNamespace(can_remove=True)),
        SimpleNamespace(id="locked", enabled=True, capabilities=SimpleNamespace(can_remove=False)),
        SimpleNamespace(id="editable-dynamic", enabled=True, capabilities=SimpleNamespace(can_remove=True)),
        SimpleNamespace(id="disabled", enabled=False, capabilities=SimpleNamespace(can_remove=True)),
    ]
    assert prompts_endpoint._get_default_prompt_config(catalog) == {
        "block_ids": ["editable-static", "editable-dynamic"]
    }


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
                "configuration_source": "tenant_custom",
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
                "configuration_source": "tenant_custom",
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
    )
    monkeypatch.setattr(prompts_endpoint, "_load_prompt_block_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(prompts_endpoint, "_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: "b" * 64)
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))
    persist = AsyncMock()
    monkeypatch.setattr(prompts_endpoint, "_persist_config", persist)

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
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_maps_atomic_resource_cas_conflict_to_structured_409(monkeypatch: pytest.MonkeyPatch) -> None:
    service = SimpleNamespace(
        preview_tenant_prompt_state=AsyncMock(return_value=({"block_ids": [], "custom_instructions": None}, [])),
        get_tenant_prompt_config=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(prompts_endpoint, "_load_prompt_block_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(prompts_endpoint, "_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)
    monkeypatch.setattr(prompts_endpoint, "project_prompt_block_ids", lambda *_args: [])
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))
    monkeypatch.setattr(
        prompts_endpoint,
        "_persist_config",
        AsyncMock(side_effect=PromptConfigRevisionConflict(7, resource_id="role")),
    )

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
    )
    monkeypatch.setattr(prompts_endpoint, "_load_prompt_block_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(prompts_endpoint, "_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(prompts_endpoint, "prompt_catalog_revision", lambda _catalog: CATALOG_REVISION)
    monkeypatch.setattr(prompts_endpoint, "get_prompt_config_service", AsyncMock(return_value=service))
    persist = AsyncMock()
    monkeypatch.setattr(prompts_endpoint, "_persist_config", persist)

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
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_root_full_preview_wrapper_uses_selected_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _agent()
    expected = SystemPromptPreviewResponse(
        system_prompt="System",
        messages=[{"role": "system", "content": "System"}],
        tokens_estimated=2,
        rendered_blocks=[{"block_id": "role", "body": "Role"}],
    )
    preview = AsyncMock(return_value=expected)
    monkeypatch.setattr(prompts_endpoint, "get_agent_by_id", AsyncMock(return_value=agent))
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
        rendered_blocks=[{"block_id": "role", "body": "Sub role"}],
    )
    preview = AsyncMock(return_value=expected)
    monkeypatch.setattr(prompts_endpoint, "get_agent_by_id", AsyncMock(return_value=parent))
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
