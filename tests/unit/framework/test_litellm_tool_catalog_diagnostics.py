from __future__ import annotations

import hashlib
import json

import pytest

from agentflow_core.llm.litellm_service import (
    _tool_catalog_diagnostics,
    _validate_tool_support,
)
from agentflow_core.llm.model_registry import ModelSpec

pytestmark = pytest.mark.usefixtures("isolate_accounting_admission_for_provider_protocol")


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
async def test_tool_schema_validation_precedes_capacity_reservation(
    method_name: str, fake_tenant_llm, recorded_admission
) -> None:
    from agentflow_core.llm.litellm_service import LiteLLMService

    service = LiteLLMService.__new__(LiteLLMService)
    service.default_model = "openai/gpt-5.5"
    service.request_timeout = 60
    tools = [{"type": "function", "name": "local_tool", "parameters": {"bad": object()}}]

    with pytest.raises(TypeError, match="not JSON serializable"):
        await getattr(service, method_name)(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.5",
            temperature=1.0,
            stream=False,
            tools=tools,
            tenant_id="tenant-a",
        )

    assert fake_tenant_llm.credential_calls == []
    assert recorded_admission.reservations == []
    assert [call.kwargs["require_tools"] for call in fake_tenant_llm.model_calls] == [True]


def test_runtime_rejects_tool_catalog_for_non_tool_model(register_model_specs) -> None:
    model_id = "openrouter/example/no-tools"
    register_model_specs(
        {
            model_id: ModelSpec(
                provider="openrouter",
                name="No tools",
                context_window=128000,
                cost_per_1k_tokens={"input": 0.001, "output": 0.001},
                supported_sampling_params=frozenset(),
                released_at="2026-07-13",
                catalog_source="openrouter",
            )
        }
    )

    with pytest.raises(ValueError, match="does not support tool calling"):
        _validate_tool_support(model_id, [{"type": "function", "name": "search"}])
    _validate_tool_support(model_id, None)
