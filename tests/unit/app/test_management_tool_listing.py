from __future__ import annotations

from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints import management
from app.endpoints.shared import ToolDryRunRequest
from framework.services.tool_service import ToolData, ToolService
from framework.tools import tool as tool_module

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_list_tools_uses_batch_persisted_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_tool = SimpleNamespace(
        id="persisted-tool",
        name="customer_echo",
        label=None,
        description="Echo a value.",
        input_schema_openai={"type": "object", "properties": {}},
        group=None,
        icon=None,
        icon_variant=None,
        icon_color=None,
        animation_type=None,
        source_type=None,
        show_in_timeline=True,
        show_in_panel=False,
        client_dependencies=[],
        version=2,
        updated_at=None,
    )

    class FakeToolManager:
        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

        @staticmethod
        def list_tools(format: str):
            assert format == "objects"
            return [runtime_tool]

    agent = SimpleNamespace(name="MainAgent", tool_manager=FakeToolManager())
    batch_calls: list[tuple[set[str], set[str]]] = []

    async def fake_get_agent_by_id(_agent_id: str):
        return agent

    async def fake_get_tools_by_ids_or_names(tool_ids: set[str], names: set[str]):
        batch_calls.append((tool_ids, names))
        return [
            ToolData(
                id="persisted-tool",
                name="customer_echo",
                description="Echo a value.",
                function_code="def customer_echo(value: str) -> dict:\n    return {'value': value}\n",
                is_system_tool=False,
                tool_type="customer_toolkit",
                metadata={"origin": "customer_toolkit", "toolkit_id": "acme_tools", "toolkit_version": "1.0.0"},
            )
        ]

    async def fail_single_tool_lookup(*_args, **_kwargs):
        raise AssertionError("list endpoint should not issue per-tool persisted lookups")

    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(ToolService, "get_tools_by_ids_or_names", fake_get_tools_by_ids_or_names)
    monkeypatch.setattr(ToolService, "get_tool", fail_single_tool_lookup)
    monkeypatch.setattr(ToolService, "get_tool_by_name", fail_single_tool_lookup)

    result = await management.list_tools(id="MainAgent", current_user=SimpleNamespace())

    assert batch_calls == [({"persisted-tool"}, {"customer_echo"})]
    assert len(result) == 1
    assert result[0].origin == "customer_toolkit"
    assert result[0].toolkit_id == "acme_tools"


@pytest.mark.asyncio
async def test_dry_run_validates_args_schema_before_sandbox_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    class FakeSecureExecutor:
        def __init__(self, timeout: float = 10.0, *, mode: str = "auto") -> None:  # noqa: ARG002
            pass

        def execute_securely(self, *_args, **_kwargs):
            raise AssertionError("dry-run must not execute invalid arguments")

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "require_tool_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_module, "SecureExecutor", FakeSecureExecutor)

    with pytest.raises(HTTPException) as exc_info:
        await management.dry_run_tool(
            ToolDryRunRequest(
                function_code="def _dry_run_tool(value: str) -> dict:\n    return {'value': value}\n",
                args_schema={
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
                arguments={},
            ),
            id="agent-main",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["message"].startswith("Parameter validation failed for tool '_dry_run_tool'")
    assert "Missing required parameter 'value'" in exc_info.value.detail["message"]
