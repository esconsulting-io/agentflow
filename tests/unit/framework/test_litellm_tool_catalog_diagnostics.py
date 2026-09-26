from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.llm.litellm_service import (
    _tool_catalog_diagnostics,
    _validate_tool_support,
)
from framework.llm.model_registry import ModelSpec, set_catalog_model_specs

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_tool_catalog_diagnostics_capture_safe_stable_identity() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search_records",
                "description": "Search records",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {"type": "function", "name": "manage_recording_bot", "parameters": {"type": "object"}},
    ]
    encoded = json.dumps(tools, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")

    assert _tool_catalog_diagnostics(tools) == {
        "tool_count": 2,
        "tool_names": ["manage_recording_bot", "search_records"],
        "tool_schema_bytes": len(encoded),
        "tool_schema_sha256": hashlib.sha256(encoded).hexdigest(),
    }


def test_tool_catalog_diagnostics_reject_non_json_tool_schemas() -> None:
    tools = [{"type": "function", "name": "local_tool", "parameters": {"bad": object()}}]

    with pytest.raises(TypeError, match="not JSON serializable"):
        _tool_catalog_diagnostics(tools)


@pytest.mark.parametrize("method_name", ["create_chat_completion", "create_response"])
async def test_tool_schema_validation_precedes_capacity_reservation(method_name: str) -> None:
    from framework.llm.litellm_service import LiteLLMService

    service = LiteLLMService.__new__(LiteLLMService)
    service.default_model = "openai/gpt-5.5"
    service.request_timeout = 60
    service.enable_cost_tracking = False
    tools = [{"type": "function", "name": "local_tool", "parameters": {"bad": object()}}]
    require_tools_values: list[object] = []

    async def _identity_model(_tenant_id: str, model: str, **_kwargs: object) -> SimpleNamespace:
        require_tools_values.append(_kwargs["require_tools"])
        return SimpleNamespace(model=model)

    credentials = AsyncMock(side_effect=AssertionError("credentials must not be resolved"))
    capacity = AsyncMock(side_effect=AssertionError("capacity must not be reserved"))
    with (
        patch("framework.llm.litellm_service.resolve_tenant_model", side_effect=_identity_model),
        patch("framework.llm.litellm_service._resolve_cached_litellm_credentials", credentials),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", capacity),
        pytest.raises(TypeError, match="not JSON serializable"),
    ):
        await getattr(service, method_name)(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.5",
            temperature=1.0,
            stream=False,
            tools=tools,
            tenant_id="tenant-a",
        )

    credentials.assert_not_awaited()
    capacity.assert_not_awaited()
    assert require_tools_values == [True]


def test_runtime_rejects_tool_catalog_for_non_tool_model() -> None:
    model_id = "openrouter/example/no-tools"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                provider="openrouter",
                name="No tools",
                context_window=128000,
                cost_per_1k_tokens={"input": 0.001, "output": 0.001},
                supported_sampling_params=frozenset(),
                released_at="2026-07-13",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:no-tools",
    )

    with pytest.raises(ValueError, match="does not support tool calling"):
        _validate_tool_support(model_id, [{"type": "function", "name": "search"}])
    _validate_tool_support(model_id, None)


@pytest.fixture(autouse=True)
def _isolate_accounting_admission_for_provider_protocol(monkeypatch):
    monkeypatch.setattr("framework.llm.litellm_service.require_provider_execution_accounting", lambda **_kwargs: None)
