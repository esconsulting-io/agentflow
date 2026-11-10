"""
Unit tests for tool filtering functionality.

Tests the core tool filtering logic in isolation without dependencies on
external services or databases.
"""

from types import SimpleNamespace
from unittest.mock import Mock

from pydantic import ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest
from framework.agent_request_options import AGENT_REQUEST_REASONING_EFFORT_VALUES
from framework.agents._models import LLMCallOverrides
import framework.agents.agent as agent_module
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.context.tool_context import set_auth_principal
from framework.execution.runtime_context import RuntimeContext
from framework.llm import litellm_service
from framework.llm.model_registry import get_model_spec, get_supported_model_ids
from framework.mcp.runtime_tool import McpTool
from framework.mcp.service import McpService
from framework.models.approval_models import ApprovalConfig
from framework.models.enums import ExecutionType
from framework.models.executable import ExecutionContext
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager
from framework.utils.kwargs_utils import build_execution_kwargs


@pytest.mark.unit
@pytest.mark.core
class TestToolManagerFiltering:
    """Test ToolManager tool filtering functionality."""

    def setup_method(self):
        """Set up test fixtures."""
        self.agent_name = "TestAgent"
        self.tool_manager = ToolManager(self.agent_name)

        # Create mock tools for testing
        self.mock_tools = []
        for i in range(3):
            mock_tool = Mock(spec=Tool)
            mock_tool.name = f"tool_{i}"
            mock_tool.id = f"tool-id-{i}"
            mock_tool.description = f"Test tool {i}"
            mock_tool.input_schema_openai = {"type": "object", "properties": {}}
            mock_tool.role = ExecutionType.TOOL
            mock_tool.label = None
            mock_tool.tags = ["test"]
            mock_tool.group = "test_group"
            mock_tool.icon = None
            mock_tool.icon_variant = None
            mock_tool.icon_color = None
            mock_tool.animation_type = None
            mock_tool.runtime_visibility = "always"
            mock_tool.approval_config = None
            tool_definition = {
                "type": "function",
                "function": {
                    "name": f"tool_{i}",
                    "description": f"Test tool {i}",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            # Mirror the fast-path cached-schema surface used by ToolManager
            # for built-in Tool/SubAgent entries.
            mock_tool._tool_definition = tool_definition
            mock_tool.get_tool_definition.return_value = tool_definition
            self.mock_tools.append(mock_tool)
            self.tool_manager.register_tool(mock_tool)

    def test_get_filtered_tools_with_none_returns_all(self):
        """Test that None filter returns all tools."""
        result = self.tool_manager.get_filtered_tools(tool_filter=None, format="names")
        expected = ["tool_0", "tool_1", "tool_2"]
        assert result == expected

    def test_get_filtered_tools_mixed_name_and_id(self):
        """Test filtering tools by both name and ID."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0", "tool-id-2"], format="names")
        expected = ["tool_0", "tool_2"]
        assert set(result) == set(expected)

    def test_get_filtered_tools_invalid_filter(self):
        """Test filtering with nonexistent tool returns empty list."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["nonexistent_tool"], format="names")
        assert result == []

    def test_unresolved_tool_filter_entries_returns_unknown_names_once(self):
        result = self.tool_manager.unresolved_tool_filter_entries(
            ["tool_0", "tool-id-1", "missing_tool", "missing_tool", "all"]
        )

        assert result == ["missing_tool", "all"]

    def test_get_filtered_tools_openai_format(self):
        """Test filtering tools returns correct OpenAI format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="openai")
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "tool_0"

    def test_get_filtered_tools_internal_format(self):
        """Test filtering tools returns correct internal format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="internal")
        assert len(result) == 1
        assert result[0]["name"] == "tool_0"
        assert result[0]["id"] == "tool-id-0"

    def test_get_filtered_tools_api_format(self):
        """Test filtering tools returns correct API format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="api")
        assert len(result) == 1
        assert result[0]["name"] == "tool_0"
        assert result[0]["id"] == "tool-id-0"
        assert "parameters" in result[0]

    def test_get_filtered_tools_objects_format(self):
        """Test filtering tools returns correct objects format."""
        result = self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="objects")
        assert len(result) == 1
        assert result[0].name == "tool_0"

    def test_get_filtered_tool_definitions(self):
        """Test get_filtered_tool_definitions convenience method."""
        result = self.tool_manager.get_filtered_tool_definitions(tool_filter=["tool_0"])
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "tool_0"

    def test_get_filtered_tools_empty_filter(self):
        """Test filtering with empty list returns no tools."""
        result = self.tool_manager.get_filtered_tools(tool_filter=[], format="names")
        assert result == []

    def test_get_filtered_tools_unsupported_format_raises_error(self):
        """Test that unsupported format raises ValueError."""
        with pytest.raises(ValueError, match="Unsupported format"):
            self.tool_manager.get_filtered_tools(tool_filter=["tool_0"], format="unsupported_format")

    @pytest.mark.parametrize(
        ("default_enabled", "override_enabled", "expected"),
        [(False, None, False), (True, None, True), (False, True, True), (True, False, False)],
    )
    def test_api_tool_listing_matches_execution_approval_without_changing_shared_default(
        self, default_enabled: bool, override_enabled: bool | None, expected: bool
    ):
        tool = self.mock_tools[0]
        tool.approval_config = ApprovalConfig(enabled=default_enabled)
        other_manager = ToolManager("OtherAgent")
        other_manager.register_tool(tool)
        if override_enabled is not None:
            self.tool_manager.set_approval_override(
                tool.name, ApprovalConfig(enabled=True) if override_enabled else None
            )

        listed = self.tool_manager.list_tools(format="api")
        filtered = self.tool_manager.get_filtered_tools(tool_filter=[tool.id], format="api")

        assert listed[0]["requires_approval"] is expected
        assert filtered[0]["requires_approval"] is expected
        assert other_manager.list_tools(format="api")[0]["requires_approval"] is default_enabled
        assert tool.approval_config.enabled is default_enabled


@pytest.mark.unit
@pytest.mark.core
class TestAgentSelectedToolResolution:
    """Test Agent selected-tool filters resolve to runtime tool names."""

    def setup_method(self):
        self.agent = Agent(
            name="TestAgent",
            description="Test agent",
            enable_reflection=False,
        )
        for name, tool_id in (
            ("search_web", "search-web-123"),
            ("send_slack_message", "send-slack-456"),
            ("search_tasks", "search-tasks-789"),
        ):
            self._register_tool(name, tool_id)

    def _register_tool(
        self,
        name: str,
        tool_id: str,
        *,
        runtime_visibility: str = "always",
        role: ExecutionType = ExecutionType.TOOL,
    ) -> None:
        mock_tool = Mock(spec=Tool)
        mock_tool.name = name
        mock_tool.id = tool_id
        mock_tool.description = f"{name} test tool"
        mock_tool.input_schema_openai = {"type": "object", "properties": {}}
        mock_tool.role = role
        mock_tool.config = SimpleNamespace(available=True)
        mock_tool.label = None
        mock_tool.tags = ["test"]
        mock_tool.group = "test_group"
        mock_tool.icon = None
        mock_tool.icon_variant = None
        mock_tool.icon_color = None
        mock_tool.animation_type = None
        mock_tool.runtime_visibility = runtime_visibility
        tool_definition = {
            "type": "function",
            "function": {
                "name": name,
                "description": mock_tool.description,
                "parameters": {"type": "object", "properties": {}},
            },
        }
        mock_tool._tool_definition = tool_definition
        mock_tool.get_tool_definition.return_value = tool_definition
        self.agent.tool_manager.register_tool(mock_tool)

    def test_installation_policy_filters_cached_and_explicit_tool_selection(self):
        from framework.extensions import register_tool_runtime_policy
        from framework.extensions.contributions import extension_contribution_registry

        snapshot = extension_contribution_registry.snapshot()
        cached = self.agent.tool_definitions
        try:
            register_tool_runtime_policy("test.runtime", disabled_tools={"search_web"})
            for selected in (None, ["search_web", "search_tasks"], ["search-web-123", "search-tasks-789"]):
                definitions = self.agent._resolve_selected_tool_definitions(selected)
                names = [entry["function"]["name"] for entry in definitions]
                expected = ["send_slack_message", "search_tasks"] if selected is None else ["search_tasks"]
                assert sorted(names) == sorted(expected)
            assert sorted(entry["function"]["name"] for entry in cached) == [
                "search_tasks",
                "search_web",
                "send_slack_message",
            ]
        finally:
            extension_contribution_registry.restore(snapshot)
        assert self.agent._resolve_selected_tool_definitions(None) == cached

    def _register_goal_mode_tool(self) -> None:
        self._register_tool("wait_until", "goal-tool-123", runtime_visibility="goal_mode")

    def _register_direct_only_tool(self) -> None:
        self._register_tool("direct_service_tool", "direct-tool-123", runtime_visibility="direct_only")

    @pytest.mark.asyncio
    async def test_user_scoped_mcp_projection_filters_llm_tool_definitions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mcp_tool = McpTool(
            name="mcp_private_records",
            description="Private records",
            mcp_config={
                "server_id": "d392c4bf-ef59-4508-b80d-580f6c27af6d",
                "remote_tool_name": "private_records",
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "output_schema": None,
                "tool_digest": "a" * 64,
                "credential_scope_policy": "user_required",
                "catalog_status": "active",
            },
            require_approval=False,
        )
        self.agent.tool_manager.register_tool(mcp_tool)

        async def _visible_for_user(tools, *, user_id, session=None):  # noqa: ANN001, ARG001
            assert {tool.name for tool in tools} == {"mcp_private_records"}
            assert user_id == "canonical-user-a"
            return set()

        monkeypatch.setattr(McpService, "resolve_user_visible_tool_names", _visible_for_user)

        definitions = self.agent._resolve_selected_tool_definitions(None)
        visible_names = await self.agent._resolve_user_visible_mcp_tool_names(
            definitions,
            user_id="canonical-user-a",
        )
        filtered = self.agent._filter_mcp_tool_definitions_by_name(
            definitions,
            visible_mcp_tool_names=visible_names,
        )

        assert "mcp_private_records" not in self.agent._tool_names_from_definitions(filtered)
        assert self.agent._tool_names_from_definitions(filtered) == {
            "search_web",
            "send_slack_message",
            "search_tasks",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["live", "mocked", "mocked-hidden"])
    async def test_conversation_start_refreshes_only_selected_stale_mcp_servers(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        mcp_tool = McpTool(
            name="mcp_private_records",
            description="Private records",
            mcp_config={
                "server_id": "d392c4bf-ef59-4508-b80d-580f6c27af6d",
                "remote_tool_name": "private_records",
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "output_schema": None,
                "tool_digest": "a" * 64,
                "credential_scope_policy": "user_required",
                "catalog_status": "active",
            },
            require_approval=False,
        )
        self.agent.tool_manager.register_tool(mcp_tool)
        candidate = SimpleNamespace(server_id=mcp_tool.mcp_config.server_id, id="credential-a")
        calls: list[tuple[str, object]] = []

        async def _candidates(**kwargs):  # noqa: ANN003, ANN202
            calls.append(("candidates", kwargs))
            return [candidate]

        async def _refresh(**kwargs):  # noqa: ANN003, ANN202
            calls.append(("refresh", kwargs))
            return 1

        async def _visible(tools, *, user_id, session=None):  # noqa: ANN001, ANN202, ARG001
            calls.append(("visible", user_id))
            return {tool.name for tool in tools} if mode != "mocked-hidden" else set()

        monkeypatch.setattr(agent_module, "get_tenant_id", lambda: "tenant-a")
        monkeypatch.setattr(McpService, "list_oauth_projection_refresh_candidates", _candidates)
        monkeypatch.setattr(McpService, "resolve_user_visible_tool_names", _visible)
        monkeypatch.setattr("framework.mcp.projection_refresh.refresh_projection_candidates", _refresh)

        definitions = self.agent._resolve_selected_tool_definitions(None)
        from framework.evals.tool_behavior import EvaluationToolMock, tool_contract_hash
        from framework.execution.runtime_context import RuntimeContext

        mock = EvaluationToolMock(
            tool_id=str(mcp_tool.id),
            tool_name=mcp_tool.name,
            contract_hash=tool_contract_hash(mcp_tool),
            response={"content": [], "isError": False},
        )
        visible = await self.agent._resolve_user_visible_mcp_tool_names(
            definitions,
            user_id="canonical-user-a",
            request_context=RuntimeContext(eval_tool_mocks=[mock.model_dump(mode="json")] if mode != "live" else []),
        )

        assert visible == ({"mcp_private_records"} if mode != "mocked-hidden" else set())
        if mode != "live":
            assert calls == [("visible", "canonical-user-a")]
            return
        candidate_kwargs = calls[0][1]
        assert isinstance(candidate_kwargs, dict)
        assert candidate_kwargs["user_id"] == "canonical-user-a"
        assert candidate_kwargs["server_ids"] == [mcp_tool.mcp_config.server_id]
        refresh_kwargs = calls[1][1]
        assert isinstance(refresh_kwargs, dict)
        assert refresh_kwargs["credentials"] == [candidate]
        assert refresh_kwargs["tenant_id"] == "tenant-a"
        assert refresh_kwargs["reason"] == "conversation_start"

    def test_goal_mode_tools_hidden_without_goal_runtime_context(self):
        self._register_goal_mode_tool()

        tools = self.agent._resolve_selected_tool_definitions(None)

        assert self.agent._tool_names_from_definitions(tools) == {
            "search_web",
            "send_slack_message",
            "search_tasks",
        }

    def test_preserves_tool_definition_identity_when_runtime_filter_removes_nothing(self):
        tools = self.agent.tool_definitions

        resolved = self.agent._resolve_selected_tool_definitions(None)

        assert resolved is tools

    def test_tool_response_conversion_cache_hits_when_runtime_filter_removes_nothing(self):
        litellm_service._TOOLS_TO_RESPONSES_CACHE.clear()
        tools = self.agent._resolve_selected_tool_definitions(None)

        converted_first = litellm_service.LiteLLMService._tools_to_responses_format(tools)
        converted_second = litellm_service.LiteLLMService._tools_to_responses_format(
            self.agent._resolve_selected_tool_definitions(None)
        )

        assert converted_second is converted_first
        assert len(litellm_service._TOOLS_TO_RESPONSES_CACHE) == 1

    @pytest.mark.asyncio
    async def test_consecutive_chat_calls_pass_same_tool_list_to_create_response(self):
        litellm_service._TOOLS_TO_RESPONSES_CACHE.clear()
        captured_tools: list[list[dict]] = []
        converted_tools: list[list[dict]] = []

        async def _fake_create_response(**kwargs):
            tools = kwargs["tools"]
            captured_tools.append(tools)
            converted_tools.append(litellm_service.LiteLLMService._tools_to_responses_format(tools))

            async def _stream():
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason=None)]
                )
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop")])

            return _stream()

        self.agent.llm_service.create_response = _fake_create_response

        for index in range(2):
            async for _event, _payload in self.agent.chat(
                messages=[{"role": "user", "content": f"hello {index}"}],
                context=ExecutionContext(call_id=f"call-{index}", conversation_history=[]),
                params=LLMCallOverrides(model="openai/gpt-5.4"),
                tools=self.agent._resolve_selected_tool_definitions(None),
                system_messages=[],
            ):
                pass

        assert captured_tools[1] is captured_tools[0]
        assert converted_tools[1] is converted_tools[0]
        assert len(litellm_service._TOOLS_TO_RESPONSES_CACHE) == 1

    def test_goal_mode_tool_filtering_returns_fresh_list_when_tool_is_hidden(self):
        unfiltered_tools = self.agent.tool_definitions
        self._register_goal_mode_tool()

        filtered_tools = self.agent._resolve_selected_tool_definitions(None)

        assert filtered_tools is not unfiltered_tools
        assert "wait_until" not in self.agent._tool_names_from_definitions(filtered_tools)

    def test_goal_mode_tools_visible_with_goal_runtime_context(self):
        self._register_goal_mode_tool()

        tools = self.agent._resolve_selected_tool_definitions(
            None,
            request_context=RuntimeContext(goal_mode_active=True),
        )

        assert "wait_until" in self.agent._tool_names_from_definitions(tools)

    @pytest.mark.parametrize("goal_mode_active", [False, True])
    def test_direct_only_tools_are_hidden_from_model_in_all_runtime_modes(self, goal_mode_active: bool) -> None:
        self._register_direct_only_tool()

        tools = self.agent._resolve_selected_tool_definitions(
            None,
            request_context=RuntimeContext(goal_mode_active=goal_mode_active),
        )

        assert "direct_service_tool" not in self.agent._tool_names_from_definitions(tools)

    def test_selected_direct_only_tool_is_not_resolvable_for_model_execution(self) -> None:
        self._register_direct_only_tool()

        assert self.agent.resolve_selected_tool_names(["direct_service_tool"]) == set()

    def test_fixture_mode_keeps_unmocked_tools_available_for_live_execution(self):
        self._register_tool("unavailable_tool", "unavailable-tool-id")

        tools = self.agent._resolve_selected_tool_definitions(
            None,
            request_context=RuntimeContext(eval_environment="core"),
        )

        assert self.agent._tool_names_from_definitions(tools) == {
            "search_web",
            "send_slack_message",
            "search_tasks",
            "unavailable_tool",
        }

    def test_fixture_mode_keeps_delegated_agents_in_the_catalog(self):
        child = SubAgent(name="RecordsAgent", description="Records")
        self.agent.tool_manager.register_tool(child)

        tools = self.agent._resolve_selected_tool_definitions(
            None,
            request_context=RuntimeContext(eval_environment="core"),
        )

        assert "RecordsAgent" in self.agent._tool_names_from_definitions(tools)

    def test_selected_goal_mode_tool_still_obeys_runtime_visibility(self):
        self._register_goal_mode_tool()

        hidden = self.agent._resolve_selected_tool_definitions(["wait_until"])
        visible = self.agent._resolve_selected_tool_definitions(
            ["wait_until"],
            request_context=RuntimeContext(goal_mode_active=True),
        )

        assert "wait_until" not in self.agent._tool_names_from_definitions(hidden)
        assert "wait_until" in self.agent._tool_names_from_definitions(visible)

    def test_resolves_selected_goal_mode_tool_with_goal_runtime_context(self):
        self._register_goal_mode_tool()

        hidden = self.agent.resolve_selected_tool_names(["wait_until"])
        visible = self.agent.resolve_selected_tool_names(
            ["wait_until"],
            request_context=RuntimeContext(goal_mode_active=True),
        )

        assert hidden == set()
        assert visible == {"wait_until"}

    def test_resolves_selected_tool_ids_to_runtime_names(self):
        resolved_names = self.agent.resolve_selected_tool_names(["send-slack-456", "search_tasks"])

        assert resolved_names == {"send_slack_message", "search_tasks"}

    @pytest.mark.parametrize(
        ("resource_type", "role", "name", "resource_id"),
        [
            ("tool", ExecutionType.TOOL, "send_slack_message", "send-slack-456"),
            ("sub_agent", ExecutionType.SUB_AGENT, "member_specialist", "member-agent-123"),
        ],
    )
    def test_signed_hq_remove_filters_model_visible_executable(
        self,
        resource_type: str,
        role: ExecutionType,
        name: str,
        resource_id: str,
    ):
        if role == ExecutionType.SUB_AGENT:
            self._register_tool(name, resource_id, role=role)
        principal = SimpleNamespace(
            runtime_provider="external",
            runtime_scope_path=[{"scopeType": "hq", "scopeId": "hq-1"}],
            runtime_context={
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "resource_type": resource_type,
                            "resource_id": resource_id,
                            "strategy": "enablement",
                            "binding_action": "remove",
                            "enabled": False,
                            "scope_type": "hq",
                            "scope_id": "hq-1",
                            "registered": True,
                        }
                    ]
                }
            },
        )

        set_auth_principal(principal)
        try:
            assert name not in self.agent.resolve_selected_tool_names(None)
            assert name not in self.agent.resolve_selected_tool_names(
                None,
                request_context=RuntimeContext(goal_mode_active=True),
            )
        finally:
            set_auth_principal(None)

    @pytest.mark.parametrize("dependency_type", ["mcp_server", "integration"])
    def test_signed_hq_remove_filters_model_visible_imported_tool_dependency(
        self,
        dependency_type: str,
    ):
        tool = self.agent.tool_manager.get_tool("send_slack_message")
        tool.mcp_config = SimpleNamespace(server_id="server-123") if dependency_type == "mcp_server" else None
        tool.integration_dependencies = (
            (SimpleNamespace(integration_id="crm"),) if dependency_type == "integration" else ()
        )
        dependency_id = "server-123" if dependency_type == "mcp_server" else "crm"
        principal = SimpleNamespace(
            runtime_provider="external",
            runtime_scope_path=[{"scopeType": "hq", "scopeId": "hq-1"}],
            runtime_context={
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "resource_type": dependency_type,
                            "resource_id": dependency_id,
                            "strategy": "enablement",
                            "binding_action": "remove",
                            "enabled": False,
                            "scope_type": "hq",
                            "scope_id": "hq-1",
                            "registered": True,
                        }
                    ]
                }
            },
        )

        set_auth_principal(principal)
        try:
            assert "send_slack_message" not in self.agent.resolve_selected_tool_names(None)
        finally:
            set_auth_principal(None)

    def test_explicit_empty_selection_disables_all_tools(self):
        assert self.agent.resolve_selected_tool_names([]) == set()

    def test_planning_selection_includes_update_plan_pair(self):
        self._register_tool("planning", "planning-tool-id")
        self._register_tool("update_plan", "update-plan-tool-id")

        resolved_names = self.agent.resolve_selected_tool_names(["planning"])

        assert resolved_names == {"planning", "update_plan"}

    def test_planning_selection_by_id_includes_update_plan_pair(self):
        self._register_tool("planning", "planning-tool-id")
        self._register_tool("update_plan", "update-plan-tool-id")

        resolved_names = self.agent.resolve_selected_tool_names(["planning-tool-id"])

        assert resolved_names == {"planning", "update_plan"}

    def test_update_plan_selection_does_not_add_planning(self):
        self._register_tool("planning", "planning-tool-id")
        self._register_tool("update_plan", "update-plan-tool-id")

        resolved_names = self.agent.resolve_selected_tool_names(["update_plan"])

        assert resolved_names == {"update_plan"}

    def test_rejects_unknown_selected_tool_entries(self):
        with pytest.raises(ValueError, match="Unknown selected_tools entries for agent 'TestAgent': missing-tool"):
            self.agent.resolve_selected_tool_names(["send-slack-456", "missing-tool"])

    def test_rejects_duplicate_selected_tool_entries(self):
        with pytest.raises(ValueError, match="duplicate value 'send_slack_message'"):
            self.agent.resolve_selected_tool_names(["send_slack_message", "send_slack_message"])

    def test_selected_tools_does_not_support_all_sentinel(self):
        with pytest.raises(ValueError, match="Unknown selected_tools entries for agent 'TestAgent': all"):
            self.agent.resolve_selected_tool_names(["all"])


@pytest.mark.unit
@pytest.mark.core
class TestKwargsUtilsToolFiltering:
    """Test kwargs_utils integration for tool filtering."""

    def test_build_execution_kwargs_includes_selected_tools(self):
        """Test build_execution_kwargs includes selected_tools from request."""
        # Create a mock request with selected_tools
        request = Mock()
        request.selected_tools = ["tool_1", "tool_2"]
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 5

        kwargs = build_execution_kwargs(request, include_llm_overrides=False, include_capabilities=False)

        assert "selected_tools" in kwargs
        assert kwargs["selected_tools"] == ["tool_1", "tool_2"]

    def test_build_execution_kwargs_with_none_selected_tools(self):
        """Test build_execution_kwargs handles None selected_tools correctly."""
        request = Mock()
        request.selected_tools = None
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 5

        kwargs = build_execution_kwargs(request, include_llm_overrides=False, include_capabilities=False)

        # selected_tools should not be in kwargs when None
        assert "selected_tools" not in kwargs

    def test_build_execution_kwargs_missing_selected_tools_attribute(self):
        """Test build_execution_kwargs when request has no selected_tools attribute."""
        request = Mock()
        # Don't set selected_tools attribute
        request.stream = True
        request.verbose = False
        request.conversation_history = []
        request.max_turns = 5

        # Remove selected_tools if Mock added it automatically
        if hasattr(request, "selected_tools"):
            delattr(request, "selected_tools")

        kwargs = build_execution_kwargs(request, include_llm_overrides=False, include_capabilities=False)

        # selected_tools should not be in kwargs when attribute doesn't exist
        assert "selected_tools" not in kwargs


@pytest.mark.unit
@pytest.mark.core
class TestBaseAgentRequestModel:
    """Test BaseAgentRequest model includes selected_tools field."""

    def test_base_agent_request_accepts_tool_approval_policies(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            tool_approval_policies={
                "always": {"tool_names": ["send_slack_message"]},
                "never": {"tool_names": ["send_slack_dm"]},
            },
        )

        assert request.tool_approval_policies is not None
        assert request.tool_approval_policies.always.tool_names == ["send_slack_message"]
        assert request.tool_approval_policies.never.tool_names == ["send_slack_dm"]

    def test_base_agent_request_accepts_global_tool_approval_policy(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            tool_approval_policies="never",
        )

        assert request.tool_approval_policies == "never"

    def test_base_agent_request_rejects_empty_tool_approval_policy_object(self):
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                tool_approval_policies={},
            )

    def test_base_agent_request_requires_tool_names_for_policy_bucket(self):
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                tool_approval_policies={"never": {}},
            )

    def test_base_agent_request_rejects_empty_tool_names_for_policy_bucket(self):
        with pytest.raises(ValidationError):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                tool_approval_policies={"never": {"tool_names": []}},
            )

    def test_base_agent_request_rejects_policy_for_disabled_selected_tool(self):
        with pytest.raises(ValidationError, match="not enabled by 'selected_tools'"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                selected_tools=[],
                tool_approval_policies={"never": {"tool_names": ["tool_2"]}},
            )

    def test_base_agent_request_allows_policy_names_when_selected_tools_may_be_ids(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            selected_tools=["tool-id-1"],
            tool_approval_policies={"never": {"tool_names": ["tool_2"]}},
        )

        assert request.tool_approval_policies is not None

    def test_base_agent_request_rejects_unknown_reasoning_overrides(self):
        with pytest.raises(ValidationError, match="reasoning_effort"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                reasoning_effort="turbo",
            )

        with pytest.raises(ValidationError, match="reasoning_summary"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                reasoning_summary="verbose",
            )

    def test_base_agent_request_accepts_response_preference_overrides(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            voice="friendly",
            style="step-by-step",
            reasoning_effort="low",
            verbosity="low",
        )

        assert request.voice == "friendly"
        assert request.style == "step-by-step"
        assert request.reasoning_effort == "low"
        assert request.verbosity == "low"

    def test_base_agent_request_accepts_every_registry_declared_effort(self):
        # Every effort a registry spec declares (including "max") must pass
        # the request allowlist, or the /models endpoint advertises values
        # the chat endpoint rejects.
        declared = {
            effort
            for model_id in get_supported_model_ids()
            for spec in [get_model_spec(model_id)]
            if spec is not None and spec.reasoning.state in {"supported", "mandatory"}
            for effort in spec.reasoning.supported_efforts
        }
        assert "max" in declared
        assert declared <= AGENT_REQUEST_REASONING_EFFORT_VALUES

        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-123",
            reasoning_effort="max",
        )
        assert request.reasoning_effort == "max"

    def test_base_agent_request_rejects_unknown_response_preference(self):
        for overrides in (
            {"voice": "pirate"},
            {"style": "flowery"},
            {"reasoning_effort": "turbo"},
        ):
            with pytest.raises(ValidationError):
                BaseAgentRequest(
                    message="Test message",
                    conversation_id="conv-123",
                    message_id="msg-123",
                    **overrides,
                )

    def test_base_agent_request_rejects_non_finite_session_context(self):
        with pytest.raises(ValidationError, match="session_context"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-123",
                session_context={"score": float("nan")},
            )


@pytest.mark.unit
@pytest.mark.core
class TestToolFilteringInterfaces:
    """Test tool filtering interfaces expected by the app layer."""

    def test_base_agent_request_without_selected_tools_field(self):
        """Test BaseAgentRequest works without selected_tools field."""
        # This mimics how existing code creates requests
        request_data = {
            "message": "Test message",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "stream": True,
            "verbose": False,
        }

        # Should work without selected_tools
        request = BaseAgentRequest(**request_data)
        assert request.message == "Test message"
        assert request.stream is True
        assert request.selected_tools is None  # Default value
