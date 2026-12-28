"""
Optimized tool registration tests using unified test utilities.

This test suite validates tool registration functionality while using standardized
testing patterns from the unified utilities and correct Tool/Registry APIs.
"""

import copy

from pydantic import BaseModel
import pytest

from agentflow_core import tool
from agentflow_core.agents.agent import Agent
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.base_client import depends_on_client
from agentflow_core.decorators.exceptions import InvalidDefinitionError
from agentflow_core.exceptions import MalformedSchemaError, ToolExecutionError, ToolValidationError
from agentflow_core.execution.executable import Executable
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution_contract import TERMINAL_OUTCOME_APPROVAL_TIMEOUT, ExecutionType
from agentflow_core.integrations.dependency_metadata import (
    TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
    ToolIntegrationDependency,
)
from agentflow_core.models.executable import EventType, ExecutionContext
from agentflow_core.runtime_resources.dependencies import resource_dependencies
from agentflow_core.tool_catalog import registered_tools, tool_resource_declarations
from agentflow_core.tools.approval_manager import ApprovalManager
from agentflow_core.tools.registry import GlobalToolRegistry, tool_registry
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_manager import ToolManager
from tests.conftest import create_unique_tool_copy
from tests.utils.agent_dispatch import execute_agent_tool

pytestmark = pytest.mark.usefixtures("mini_model_policy_for_tenant_a")

# Mark all tests in this module as unit tests


def _remove_registered_tool(tool_name: str) -> None:
    with tool_registry._lock:
        removed_tool = tool_registry._tools_by_name.pop(tool_name, None)
        if removed_tool is not None:
            tool_registry._tools_by_id.pop(removed_tool.id, None)


class TestToolDecorator:
    """Test the @tool decorator functionality."""

    def test_basic_tool_creation(self, isolated_service_registry):  # noqa: ARG002
        """Test basic tool creation with @tool decorator."""

        @tool(name="basic_test_tool", parallel_safe=True)
        async def basic_function(message: str):
            """A basic test tool."""
            return f"Processed: {message}"

        tool_instance = basic_function.get()

        assert tool_instance.name == "basic_test_tool"
        assert tool_instance.description == "A basic test tool."
        assert tool_instance.parallel_safe is True

    def test_docstring_long_description_reaches_generated_schema_without_args_section(self, isolated_service_registry):  # noqa: ARG002
        @tool(name="multi_paragraph_docstring_tool")
        async def multi_paragraph_docstring_tool(topic: str) -> str:
            """Summarize the implementation.

            Use this when routing guidance matters across paragraphs.

            Args:
                topic: The topic to inspect. This sentence belongs to the parameter only.

            Returns:
                A routed result.
            """
            return topic

        tool_definition = multi_paragraph_docstring_tool.get().get_tool_definition()
        description = tool_definition["function"]["description"]
        parameters = tool_definition["function"]["parameters"]

        assert "Summarize the implementation." in description
        assert "Use this when routing guidance matters across paragraphs." in description
        assert "Args:" not in description
        assert "This sentence belongs to the parameter only." not in description
        assert (
            parameters["properties"]["topic"]["description"]
            == "The topic to inspect. This sentence belongs to the parameter only."
        )

    def test_tool_description_does_not_append_auto_return_type_suffix(
        self,
        isolated_service_registry,  # noqa: ARG002
    ):
        @tool(name="return_type_description_tool")
        async def return_type_description_tool() -> str:
            """Describe only the routing guidance."""
            return "ok"

        description = return_type_description_tool.get().get_tool_definition()["function"]["description"]

        assert description == "Describe only the routing guidance."
        assert "Returns:" not in description
        assert "Return type:" not in description

    def test_tool_description_preserves_return_prose_without_suffix(self, isolated_service_registry):  # noqa: ARG002
        @tool(name="return_prose_description_tool")
        async def return_prose_description_tool() -> str:
            """Returns a routed result."""
            return "ok"

        description = return_prose_description_tool.get().get_tool_definition()["function"]["description"]

        assert description == "Returns a routed result."
        assert "Return type:" not in description

    def test_numpydoc_long_description_reaches_generated_schema_without_parameters_section(
        self,
        isolated_service_registry,  # noqa: ARG002
    ):
        @tool(name="numpydoc_description_tool")
        async def numpydoc_description_tool(query: str) -> str:
            """Summarize NumPy style behavior.

            Route here when NumPy-style docstrings carry guidance.

            Parameters
            ----------
            query : str
                The query to inspect. This sentence belongs to the parameter only.

            Returns
            -------
            str
                A routed result.
            """
            return query

        tool_definition = numpydoc_description_tool.get().get_tool_definition()
        description = tool_definition["function"]["description"]
        parameters = tool_definition["function"]["parameters"]

        assert description == (
            "Summarize NumPy style behavior.\n\nRoute here when NumPy-style docstrings carry guidance."
        )
        assert "Parameters" not in description
        assert "Returns" not in description
        assert "The query to inspect. This sentence belongs to the parameter only." not in description
        assert (
            parameters["properties"]["query"]["description"]
            == "The query to inspect. This sentence belongs to the parameter only."
        )

    def test_tool_with_parameters(self, isolated_service_registry):  # noqa: ARG002
        """Test tool creation with typed parameters."""

        @tool(name="parameterized_tool")
        async def parameterized_function(text: str, count: int = 1, flag: bool = False):
            """A tool with parameters."""
            return {"text": text, "count": count, "flag": flag}

        tool_instance = parameterized_function.get()

        assert tool_instance.name == "parameterized_tool"
        assert tool_instance.args_schema is not None

        schema = tool_instance.get_tool_definition()["function"]["parameters"]
        assert {name: field["type"] for name, field in schema["properties"].items()} == {
            "text": "string",
            "count": "integer",
            "flag": "boolean",
        }
        assert schema["required"] == ["text"]

    def test_tool_decorator_registers_a_definition_without_consumers(self, isolated_service_registry):  # noqa: ARG002
        @tool(name="decorator_global_tool")
        async def empty_global_tool():
            """Fixture empty global tool."""
            return "empty"

        assert tool_registry.get_tool("decorator_global_tool") is empty_global_tool.get()

    def test_tool_tags_preserve_exact_values(self, isolated_service_registry):  # noqa: ARG002
        @tool(name="tagged_test_tool", tags=["crm", "records"])
        async def tagged_function() -> str:
            """Fixture tagged function."""
            return "ok"

        assert tagged_function.get().tags == ["crm", "records"]

    def test_tool_description_does_not_append_return_annotation(self, isolated_service_registry):  # noqa: ARG002
        class DecoratorResult(BaseModel):
            value: str

        @tool(name="annotated_description_tool")
        async def annotated_function() -> DecoratorResult:
            """Return a structured result."""
            return DecoratorResult(value="ok")

        description = annotated_function.get().description

        assert description == "Return a structured result."
        assert "Returns:" not in description
        assert "DecoratorResult" not in description

    @pytest.mark.parametrize(
        ("tags", "expected"),
        [
            ("crm", "tags must be a list"),
            (["crm", "crm"], "duplicate value 'crm'"),
            ([" crm"], "cannot contain leading or trailing whitespace"),
            ([""], "cannot be blank"),
        ],
    )
    def test_tool_tags_reject_repaired_values(
        self,
        isolated_service_registry,  # noqa: ARG002
        tags: object,
        expected: str,
    ):
        with pytest.raises(InvalidDefinitionError, match=expected):

            @tool(name="bad_tagged_test_tool", tags=tags)  # type: ignore[arg-type]
            async def tagged_function() -> str:
                """Fixture tagged function."""
                return "ok"

    def test_depends_on_client_metadata_with_tool_first_order(self, isolated_service_registry):  # noqa: ARG002
        """@depends_on_client should mark a decorated Tool when stacked outside @tool."""

        @depends_on_client("graphql")
        @tool(name="client_dependency_outer_tool")
        async def client_dependency_outer_tool() -> str:
            """Fixture client dependency outer tool."""
            return "ok"

        tool_instance = client_dependency_outer_tool.get()

        assert tool_instance.client_dependencies == ("graphql",)
        assert tool_instance.to_dict()["client_dependencies"] == ["graphql"]

    def test_depends_on_client_metadata_with_function_first_order(self, isolated_service_registry):  # noqa: ARG002
        """@tool should read dependency metadata from the raw function."""

        @tool(name="client_dependency_inner_tool")
        @depends_on_client("youtube")
        async def client_dependency_inner_tool() -> str:
            """Fixture client dependency inner tool."""
            return "ok"

        assert client_dependency_inner_tool.get().client_dependencies == ("youtube",)

    def test_always_cache_hint_applies_when_cache_registration_happens_first(self, isolated_service_registry):  # noqa: ARG002
        from agentflow_core.tools import result_summarizers

        tool_name = "cached_hint_order_fixture"
        try:
            result_summarizers.register_cached_tool(
                tool_name=tool_name,
                summarizer=lambda result: result,
                items_key="items",
            )

            @tool(name=tool_name, description="Order-sensitive fixture.", cache="always")
            async def cached_hint_order_fixture() -> dict:
                return {"items": []}

            description = cached_hint_order_fixture.get().get_tool_definition()["function"]["description"]
            assert result_summarizers.CACHED_RESULT_DESCRIPTION_HINT in description
        finally:
            result_summarizers._REGISTRY.pop(tool_name, None)
            _remove_registered_tool(tool_name)

    def test_always_cache_hint_applies_when_cache_registration_happens_last(self, isolated_service_registry):  # noqa: ARG002
        from agentflow_core.tools import result_summarizers

        tool_name = "cached_hint_late_registration_fixture"
        try:

            @tool(name=tool_name, description="Late cache fixture.", cache="always")
            async def cached_hint_late_registration_fixture() -> dict:
                return {"items": []}

            initial_description = cached_hint_late_registration_fixture.get().get_tool_definition()["function"][
                "description"
            ]
            assert result_summarizers.CACHED_RESULT_DESCRIPTION_HINT in initial_description

            result_summarizers.register_cached_tool(
                tool_name=tool_name,
                summarizer=lambda result: result,
                items_key="items",
            )

            description = cached_hint_late_registration_fixture.get().get_tool_definition()["function"]["description"]
            assert result_summarizers.CACHED_RESULT_DESCRIPTION_HINT in description
        finally:
            result_summarizers._REGISTRY.pop(tool_name, None)
            _remove_registered_tool(tool_name)

    def test_tool_integration_dependencies_are_registered(self, isolated_service_registry, isolate_tool_registry):  # noqa: ARG002
        """@tool(integration_dependencies=...) reaches the Tool instance and catalog serializer."""
        isolate_tool_registry()

        @tool(
            name="integration_dependency_tool",
            integration_dependencies=(
                {"provider_id": "perplexity", "capability": "web_search"},
                ToolIntegrationDependency(
                    provider_id="reddit",
                    required=False,
                    capability="social_discussions",
                    visibility=TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
                ),
            ),
        )
        async def integration_dependency_tool() -> str:
            """Fixture integration dependency tool."""
            return "ok"

        tool_instance = integration_dependency_tool.get()
        assert registered_tools.get().get_tool("integration_dependency_tool") is tool_instance
        assert tool_instance in tool_resource_declarations()
        with registered_tools.override(None):
            assert tool_resource_declarations() == ()
        assert registered_tools.get().get_tool(tool_instance.id) is tool_instance

        assert tool_instance.integration_dependencies == (
            ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),
            ToolIntegrationDependency(
                provider_id="reddit",
                required=False,
                capability="social_discussions",
                visibility=TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
            ),
        )
        assert tool_registry.get_tool("integration_dependency_tool").integration_dependencies == (
            ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),
            ToolIntegrationDependency(
                provider_id="reddit",
                required=False,
                capability="social_discussions",
                visibility=TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
            ),
        )
        assert tool_instance.to_dict()["integration_dependencies"] == [
            {
                "provider_id": "perplexity",
                "required": True,
                "visibility": "catalog",
                "capability": "web_search",
            }
        ]

    def test_tool_integration_dependencies_reject_malformed_reference(self, isolated_service_registry):  # noqa: ARG002
        with pytest.raises(ValueError, match="Unsupported integration dependency provider_id"):

            @tool(
                name="invalid_integration_dependency_tool",
                integration_dependencies=({"provider_id": "not/a/provider"},),
            )
            async def invalid_integration_dependency_tool() -> str:
                """Fixture invalid integration dependency tool."""
                return "ok"

        with pytest.raises(ValueError, match="Integration 'youtube' does not declare capability 'weather'"):

            @tool(
                name="undeclared_capability_dependency_tool",
                integration_dependencies=({"provider_id": "youtube", "capability": "weather"},),
            )
            async def undeclared_capability_dependency_tool() -> str:
                """Fixture dependency on a capability its integration does not declare."""
                return "ok"

    def test_duplicate_decorator_name_with_different_function_raises(self, isolated_service_registry):  # noqa: ARG002
        """Duplicate decorator names must not silently keep stale behavior."""
        unique_name = "duplicate_decorator_conflict"

        @tool(name=unique_name)
        async def first_tool(value: int):
            """Fixture first tool."""
            return value

        with pytest.raises(ValueError, match="Conflicting tool registration"):

            @tool(name=unique_name)
            async def second_tool(value: int):
                """Fixture second tool."""
                return value + 1

        assert tool_registry.get_tool(unique_name) is first_tool.get()

    def test_redecorating_same_tool_identity_replaces_registered_instance(self, isolated_service_registry):  # noqa: ARG002
        unique_name = "redecorated_contract_tool"

        @tool(name=unique_name, description="Old description", tags=["old"], evictable=True)
        async def reloadable_contract_tool(old_value: int) -> int:
            return old_value

        instance = reloadable_contract_tool.get()
        assert instance.input_schema_openai["properties"]["old_value"]["type"] == "integer"

        async def replacement(new_value: str, limit: int = 1) -> str:
            return f"{new_value}:{limit}"

        replacement.__module__ = instance.func.__module__
        replacement.__qualname__ = instance.func.__qualname__

        redecorated = tool(name=unique_name, description="New description")(replacement)
        replaced = redecorated.get()

        assert replaced is not instance
        assert tool_registry.get_tool(unique_name) is replaced
        assert tool_registry.get_tool(replaced.id) is replaced
        assert tool_registry.get_tool(instance.id) is None
        assert replaced.tags == []
        assert replaced.evictable is False
        assert set(replaced.input_schema_openai["properties"]) == {"new_value", "limit"}
        assert replaced.get_tool_definition()["function"]["description"].startswith("New description")

    def test_tool_with_complex_types(self, isolated_service_registry):  # noqa: ARG002
        """Test tool with complex parameter types."""

        @tool(name="complex_tool")
        async def complex_function(
            items: list[str],
            mapping: dict[str, int],
            optional_value: float | None = None,
        ):
            """A tool with complex types."""
            return {
                "items_count": len(items),
                "mapping_keys": list(mapping.keys()),
                "has_optional": optional_value is not None,
            }

        tool_instance = complex_function.get()

        assert tool_instance.name == "complex_tool"
        assert tool_instance.args_schema is not None

    def test_tool_timeout_is_applied(self, isolated_service_registry):  # noqa: ARG002
        """Test timeout decorator kwarg reaches the Tool instance via Executable."""

        @tool(name="timed_tool", timeout=600)
        async def timed_function():
            """Fixture timed function."""
            return "ok"

        assert timed_function.get().timeout == 600

    def test_tool_evictable_flag_is_applied(self, isolated_service_registry):  # noqa: ARG002
        """@tool(evictable=True) reaches the Tool instance and the registry."""

        @tool(name="evictable_tool", evictable=True)
        async def evictable_function():
            """Fixture evictable function."""
            return "ok"

        assert evictable_function.get().evictable is True
        assert tool_registry.get_tool("evictable_tool").evictable is True

    def test_tool_evictable_defaults_to_false(self, isolated_service_registry):  # noqa: ARG002
        """Tools must opt in to eviction — the default is False."""

        @tool(name="non_evictable_tool")
        async def non_evictable_function():
            """Fixture non evictable function."""
            return "ok"

        assert non_evictable_function.get().evictable is False
        assert tool_registry.get_tool("non_evictable_tool").evictable is False

    def test_tool_approval_config_accepts_dict_and_model(self, isolated_service_registry):  # noqa: ARG002
        """Test require_approval accepts full ApprovalConfig inputs."""

        @tool(name="dict_approval_tool", require_approval={"timeout_seconds": 120, "escalate_on_timeout": True})
        async def dict_approval_function():
            """Fixture dict approval function."""
            return "ok"

        @tool(name="model_approval_tool", require_approval=ApprovalConfig(timeout_seconds=180))
        async def model_approval_function():
            """Fixture model approval function."""
            return "ok"

        dict_config = dict_approval_function.get().approval_config
        model_config = model_approval_function.get().approval_config

        assert dict_config is not None
        assert dict_config.timeout_seconds == 120
        assert dict_config.escalate_on_timeout is True
        assert model_config is not None
        assert model_config.timeout_seconds == 180

    def test_tool_approval_defaults_to_no_timeout(self, isolated_service_registry):  # noqa: ARG002
        @tool(name="approval_without_timeout", require_approval=True)
        async def approval_without_timeout():
            """Fixture approval without timeout."""
            return "ok"

        approval_config = approval_without_timeout.get().approval_config

        assert approval_config is not None
        assert approval_config.enabled is True
        assert approval_config.timeout_seconds is None

    def test_tool_approval_config_rejects_non_bool_scalars(self, isolated_service_registry):  # noqa: ARG002
        """Integer falsy values are not the same API contract as require_approval=False."""

        with pytest.raises(InvalidDefinitionError, match="require_approval"):

            @tool(name="invalid_scalar_approval_tool", require_approval=0)
            async def invalid_scalar_approval_function():
                """Fixture invalid scalar approval function."""
                return "ok"

    def test_duplicate_tool_names_fail_loudly(self, isolated_service_registry):  # noqa: ARG002
        """Test two different functions cannot silently share a tool name."""

        @tool(name="duplicate_name_tool")
        async def first_function():
            """Fixture first function."""
            return "first"

        with pytest.raises(ValueError, match="Conflicting tool registration"):

            @tool(name="duplicate_name_tool")
            async def second_function():
                """Fixture second function."""
                return "second"


class TestGlobalToolRegistry:
    """Test global tool registry functionality."""

    def test_tool_auto_registration(self, isolated_service_registry):  # noqa: ARG002
        """Test that tools are automatically registered."""
        initial_count = len(tool_registry.list_all_tools())

        @tool(name="auto_registered_tool")
        async def auto_function():
            """Auto-registered tool."""
            return "success"

        # Tool should be automatically registered
        all_tools = tool_registry.list_all_tools()
        tool_names = [t.name for t in all_tools]

        assert "auto_registered_tool" in tool_names
        assert len(all_tools) > initial_count

    def test_resource_dependencies_track_global_registration_and_restore(self):
        tool = Tool(name="declaration_probe", description="probe", func=lambda: "probe", required_skills=["research"])
        key = ("tool", tool.name)
        private = GlobalToolRegistry()
        private.register_tool(tool)
        assert key not in resource_dependencies()
        snapshot = tool_registry.snapshot()
        try:
            tool_registry.register_tool(tool)
            assert resource_dependencies()[key] == {("tool", "load_skill"), ("skill", "research")}
        finally:
            tool_registry.restore(snapshot)
        assert key not in resource_dependencies()

    def test_registry_registers_definitions_without_consumer_arguments(self):
        registry = GlobalToolRegistry()
        none_target_tool = Tool(name="none_target_tool", description="schema", func=lambda: "none")
        empty_target_tool = Tool(name="empty_target_tool", description="schema", func=lambda: "empty")

        registry.register_tool(none_target_tool)
        registry.register_tool(empty_target_tool)

        assert {tool.name for tool in registry.list_all_tools()} == {"none_target_tool", "empty_target_tool"}

    def test_tool_manager_duplicate_name_rejects_without_partial_id_insert(self):
        manager = ToolManager(agent_name="TestAgent")
        first = Tool(name="same_name", description="first", func=lambda: "first")
        second = Tool(name="same_name", description="second", func=lambda: "second")

        manager.register_tool(first)

        with pytest.raises(ValueError, match="Duplicate tool name"):
            manager.register_tool(second)

        assert manager.get_tool("same_name") is first
        assert manager.get_tool_by_id(first.id) is first
        assert manager.get_tool_by_id(second.id) is None

    def test_tool_manager_replace_restores_previous_tool_after_registration_failure(self):
        manager = ToolManager(agent_name="TestAgent")
        existing = Tool(name="existing", description="existing", func=lambda: "existing")
        conflicting_id = Tool(name="other", description="other", func=lambda: "other")
        replacement = Tool(name="existing", description="replacement", func=lambda: "replacement")
        replacement._id = conflicting_id.id

        manager.register_tool(existing)
        manager.register_tool(conflicting_id)
        manager.set_approval_override("existing", None)
        manager.set_execution_timeout_override("existing", 12)

        with pytest.raises(ValueError, match="Duplicate tool ID"):
            manager.replace_tool(replacement)

        assert manager.get_tool("existing") is existing
        assert manager.get_tool("other") is conflicting_id
        assert manager.has_approval_override("existing")
        assert manager.get_approval_override("existing") is None
        assert manager.has_execution_timeout_override("existing")
        assert manager.get_execution_timeout_override("existing") == 12

    def test_tool_manager_replace_preserves_approval_override(self):
        manager = ToolManager(agent_name="TestAgent")
        existing = Tool(name="existing", description="existing", func=lambda: "existing")
        replacement = Tool(name="existing", description="replacement", func=lambda: "replacement")

        manager.register_tool(existing)
        manager.set_approval_override("existing", None)
        manager.set_execution_timeout_override("existing", 12)

        manager.replace_tool(replacement)

        assert manager.get_tool("existing") is replacement
        assert manager.has_approval_override("existing")
        assert manager.get_approval_override("existing") is None
        assert manager.has_execution_timeout_override("existing")
        assert manager.get_execution_timeout_override("existing") == 12

    def test_tool_manager_rejects_non_numeric_execution_timeout_override(self):
        manager = ToolManager(agent_name="TestAgent")

        with pytest.raises(ValueError, match="execution_timeout"):
            manager.set_execution_timeout_override("search", "30")  # type: ignore[arg-type]

    def test_tool_rejects_non_numeric_execution_timeout_override(self):
        instance = Tool(name="search", description="Search", func=lambda: "ok")

        with pytest.raises(ToolExecutionError, match="execution_timeout_override"):
            instance._effective_execution_timeout("30")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_approval_workflow_emits_escalation_before_final_timeout(self, monkeypatch):
        from agentflow_core.database.connection import set_current_tenant
        from tests.fixtures.principals import set_full_context_fixture

        set_full_context_fixture(None, "tenant-a", "user-approval")
        set_current_tenant("tenant-a")
        manager = ApprovalManager()
        handle_timeout = manager._handle_request_timeout

        async def handle_timeout_immediately(
            request_id: str,
            _timeout_seconds: int,
            escalate_on_timeout: bool = False,
        ) -> None:
            await handle_timeout(request_id, 0, escalate_on_timeout)

        monkeypatch.setattr(manager, "_handle_request_timeout", handle_timeout_immediately)
        monkeypatch.setattr("agentflow_core.tools.executable_approval.get_approval_manager", lambda: manager)
        instance = Tool(
            name="approval_search",
            description="Search with approval",
            func=lambda: "ok",
            approval_config=ApprovalConfig(
                enabled=True,
                timeout_seconds=30,
                escalate_on_timeout=True,
            ),
        )
        context = ExecutionContext(call_id="approval_call", root_call_id="approval_call", user_id="user-approval")
        events = []

        runtime = build_tool_runtime_context(
            call_id=context.call_id, request_context=RuntimeContext(memory_enabled=True, interactive_client=True)
        )

        async for event in instance._handle_approval_workflow({}, context, runtime):
            events.append(event)

        assert [event.type for event in events] == [
            EventType.APPROVAL_REQUIRED,
            EventType.APPROVAL_ESCALATED,
            EventType.APPROVAL_TIMEOUT,
        ]
        assert events[-1].metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_TIMEOUT

    def test_get_openai_tools_returns_stable_cached_identity_without_deepcopy(self):
        """Repeated calls return the same cached object (no per-turn deepcopy).

        The LLM request path treats the tool definitions read-only and the
        identity-keyed caches in ``litellm_service`` rely on stable object
        identity, so ``get_openai_tools`` must not rebuild or copy on the hot
        read path.
        """
        manager = ToolManager(agent_name="CopyAgent")

        def schema_tool(query: str, limit: int = 10) -> str:
            return f"{query}:{limit}"

        instance = Tool(name="schema_tool", description="schema", func=schema_tool)
        manager.register_tool(instance)

        original_definition = copy.deepcopy(instance._tool_definition)

        first = manager.get_openai_tools()
        second = manager.get_openai_tools()

        # Same list object and same nested dicts across calls — no deepcopy.
        assert first is second
        assert first[0] is second[0]
        assert first[0]["function"]["parameters"] is second[0]["function"]["parameters"]

        # Building the cached definition never mutates the tool's shared
        # ``_tool_definition`` (only a fresh outer/function container is built).
        assert instance._tool_definition == original_definition
        assert first[0] is not instance._tool_definition

        # The schema content the model sees is unchanged: the parameter schema
        # is shared by reference with the tool's immutable cached schema.
        assert first[0]["type"] == "function"
        assert first[0]["function"]["description"] == "schema"
        assert first[0]["function"]["parameters"] is instance._openai_parameters_schema
        assert set(first[0]["function"]["parameters"]["properties"]) == {"query", "limit"}

    def test_tool_schema_exposes_blocking_only_for_async_capable_tools(self):
        def schema_tool(query: str, limit: int = 10) -> str:
            return f"{query}:{limit}"

        sync_tool = Tool(name="sync_schema_tool", description="schema", func=schema_tool)
        async_tool = Tool(
            name="async_schema_tool",
            description="schema",
            func=schema_tool,
            auth="service",
            supports_async=True,
        )

        assert "blocking" not in sync_tool.input_schema_openai["properties"]
        assert async_tool.input_schema_openai["properties"]["blocking"]["default"] is True
        assert "blocking" not in async_tool.args_schema.model_fields

    def test_signature_tool_rejects_unknown_optional_argument_name(self):
        def schema_tool(query: str, limit: int = 10) -> str:
            return f"{query}:{limit}"

        instance = Tool(name="strict_signature_schema_tool", description="schema", func=schema_tool)

        with pytest.raises(ToolValidationError) as exc_info:
            instance.validate_parameters({"query": "status", "limti": 2})

        message = exc_info.value.message
        assert "Unknown parameter 'limti'" in message
        assert "Valid parameters:" in message
        assert "query" in message
        assert "limit" in message
        assert "Required parameters" in message
        assert "Optional parameters" in message
        assert exc_info.value.details["valid_fields"] == ["query", "limit"]

    def test_argument_validation_failure_is_a_warning_and_a_metric(self, monkeypatch):
        """CQ-119: the model retries bad arguments, so they are counted and logged at WARNING, never ERROR."""
        import agentflow_core.tools.tool as tool_module

        def schema_tool(query: str) -> str:
            return query

        instance = Tool(name="counted_validation_tool", description="schema", func=schema_tool)
        increments: list[tuple[str, list[str] | None]] = []
        levels: list[str] = []
        monkeypatch.setattr(tool_module, "safe_increment", lambda metric, tags=None: increments.append((metric, tags)))
        monkeypatch.setattr(tool_module.logger, "warning", lambda *_args, **_kwargs: levels.append("warning"))
        monkeypatch.setattr(tool_module.logger, "error", lambda *_args, **_kwargs: levels.append("error"))

        with pytest.raises(ToolValidationError):
            instance.validate_parameters({"querry": "status"})

        assert increments == [("tool.parameter_validation_failed", ["tool:counted_validation_tool"])]
        assert levels == ["warning"]

    def test_openai_schema_tool_rejects_unknown_argument_name(self):
        def schema_tool(query: str, limit: int = 10):
            return {"query": query, "limit": limit}

        instance = Tool(
            name="strict_openai_schema_tool",
            description="schema",
            func=schema_tool,
            args_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "default": 10},
                },
                "required": ["query"],
            },
        )

        with pytest.raises(ToolValidationError) as exc_info:
            instance.validate_parameters({"query": "status", "limti": 2})

        message = exc_info.value.message
        assert "Unknown parameter 'limti'" in message
        assert "Valid parameters:" in message
        assert "query" in message
        assert "limit" in message
        assert "Required parameters" in message
        assert "Optional parameters" in message
        assert exc_info.value.details["valid_fields"] == ["query", "limit"]

    def test_var_kwargs_tool_is_rejected_at_construction(self):
        def schema_tool(query: str, **kwargs) -> dict[str, object]:
            return {"query": query, **kwargs}

        with pytest.raises(MalformedSchemaError, match=r"\*\*kwargs"):
            Tool(name="strict_var_kwargs_extra_tool", description="schema", func=schema_tool)

    def test_tool_execution_policy_validates_auth_and_async_contract(self):
        def schema_tool(query: str) -> str:
            return query

        with pytest.raises(ValueError, match="parallel_safe must be a boolean"):
            Tool(name="bad_parallel_policy", description="schema", func=schema_tool, parallel_safe="true")  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="Invalid auth"):
            Tool(name="bad_auth_tool", description="schema", func=schema_tool, auth="m2m")  # type: ignore[arg-type]

        with pytest.raises(TypeError, match="auth.*string or None"):
            Tool(name="typed_auth_tool", description="schema", func=schema_tool, auth=123)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="auth='user'.*supports_async=True"):
            Tool(
                name="user_async_tool",
                description="schema",
                func=schema_tool,
                auth="user",
                supports_async=True,
            )

        with pytest.raises(ValueError, match="must declare auth='service' or auth='internal'"):
            Tool(name="missing_async_auth_tool", description="schema", func=schema_tool, supports_async=True)

    def test_tool_rejects_blocking_as_business_parameter(self):
        class InvalidArgsSchema(BaseModel):
            query: str
            blocking: bool

        def invalid_signature(query: str, blocking: bool) -> str:
            return query if blocking else ""

        with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
            Tool(name="invalid_blocking_signature", description="schema", func=invalid_signature)

        with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
            Tool(
                name="invalid_blocking_schema",
                description="schema",
                function_code="export function invalid_blocking_schema(query) {\n  return query;\n}\n",
                sandbox_mode="sugarbun",
                args_schema={
                    "type": "object",
                    "properties": {"blocking": {"type": "boolean"}},
                    "required": ["blocking"],
                },
            )

        with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
            Tool(
                name="invalid_blocking_model",
                description="schema",
                function_code="export function invalid_blocking_model(query) {\n  return query;\n}\n",
                sandbox_mode="sugarbun",
                args_schema=InvalidArgsSchema,
            )

    def test_get_openai_tools_cache_invalidates_on_registration_change(self):
        manager = ToolManager(agent_name="CopyAgent")
        first_tool = Tool(name="first_tool", description="first", func=lambda x: x)
        manager.register_tool(first_tool)

        cached = manager.get_openai_tools()
        assert {d["function"]["name"] for d in cached} == {"first_tool"}

        manager.register_tool(Tool(name="second_tool", description="second", func=lambda x: x))
        rebuilt = manager.get_openai_tools()

        assert rebuilt is not cached
        assert {d["function"]["name"] for d in rebuilt} == {"first_tool", "second_tool"}

    def test_openai_tools_preserve_public_get_tool_definition_fallback(self):
        class PublicDefinitionExecutable(Executable):
            def __init__(self):
                super().__init__(name="public_definition_tool", description="public definition")
                self._id = "public-definition-tool-id"

            @property
            def id(self):
                return self._id

            @property
            def role(self):
                return ExecutionType.TOOL

            @property
            def input_schema_openai(self):
                return {"type": "object", "properties": {}}

            def get_tool_definition(self):
                return {
                    "type": "function",
                    "function": {
                        "name": self.name,
                        "description": self.description,
                        "parameters": self.input_schema_openai,
                    },
                }

            async def _do(self, _input, _context, **_kwargs):
                if False:
                    yield None

        manager = ToolManager(agent_name="PublicDefinitionAgent")
        manager.register_tool(PublicDefinitionExecutable())

        [definition] = manager.get_openai_tools()

        assert definition["function"]["name"] == "public_definition_tool"
        assert definition["function"]["parameters"] == {"type": "object", "properties": {}}

    def test_openai_tool_definitions_use_safe_aliases_for_display_names(self):
        manager = ToolManager(agent_name="AliasAgent")
        instance = Tool(name="Customer Success Renewal Room", description="copy", func=lambda x: x)
        manager.register_tool(instance)

        [definition] = manager.get_openai_tools()
        llm_name = definition["function"]["name"]

        assert llm_name != instance.name
        assert llm_name.startswith("Customer_Success_Renewal_Room_")
        assert manager.resolve_tool_name(llm_name) == instance.name
        assert manager.get_tool(llm_name) is instance
        assert manager.list_tools(format="names") == [instance.name]

    def test_filtered_openai_tool_definitions_use_safe_aliases(self):
        manager = ToolManager(agent_name="FilteredAliasAgent")
        instance = Tool(name="123 CRM: Query!", description="copy", func=lambda x: x)
        manager.register_tool(instance)

        [definition] = manager.get_filtered_tool_definitions([instance.name])

        assert definition["function"]["name"] != instance.name
        assert manager.get_tool(definition["function"]["name"]) is instance

    def test_llm_safe_aliases_do_not_collide_with_valid_tool_names(self):
        manager = ToolManager(agent_name="AliasCollisionAgent")
        valid = Tool(name="Customer_Success_Renewal_Room", description="valid", func=lambda x: x)
        display = Tool(name="Customer Success Renewal Room", description="display", func=lambda x: x)
        manager.register_tool(valid)
        manager.register_tool(display)

        definitions = manager.get_openai_tools()
        llm_names = [definition["function"]["name"] for definition in definitions]

        assert len(llm_names) == len(set(llm_names))
        assert "Customer_Success_Renewal_Room" in llm_names
        assert manager.get_tool("Customer_Success_Renewal_Room") is valid
        assert any(manager.resolve_tool_name(name) == display.name for name in llm_names if name != valid.name)

    def test_agent_allowed_tool_names_use_runtime_names_for_llm_aliases(self):
        agent = Agent(name="AliasAllowedAgent")
        instance = Tool(name="Support Automation Desk", description="copy", func=lambda x: x)
        agent.tool_manager.register_tool(instance)

        [definition] = agent.tool_manager.get_filtered_tool_definitions([instance.name])
        llm_name = definition["function"]["name"]

        assert llm_name != instance.name
        assert agent._tool_names_from_definitions([definition]) == {instance.name}

    def test_tool_retrieval_from_registry(self, isolated_service_registry):  # noqa: ARG002
        """Test retrieving tools from global registry."""

        @tool(name="retrievable_tool")
        async def retrievable_function():
            """A retrievable tool."""
            return "retrieved"

        retrieved_tool = tool_registry.get_tool("retrievable_tool")

        assert retrieved_tool is not None
        assert retrieved_tool.name == "retrievable_tool"

    def test_tool_listing(self, isolated_service_registry):  # noqa: ARG002
        """Test listing all tools in registry."""
        # Create multiple tools
        tool_names = ["list_tool_1", "list_tool_2", "list_tool_3"]

        for name in tool_names:

            @tool(name=name)
            async def list_function():
                """Fixture list function."""
                return "listed"

        all_tools = tool_registry.list_all_tools()
        existing_names = [t.name for t in all_tools]

        for name in tool_names:
            assert name in existing_names

    def test_registry_clear_functionality(self, isolated_service_registry):  # noqa: ARG002
        """Test registry clear functionality."""
        original_tools_by_name = dict(tool_registry._tools_by_name)
        original_tools_by_id = dict(tool_registry._tools_by_id)
        original_sub_agent_evictability = dict(tool_registry._sub_agent_evictability)
        original_tenant_states = dict(tool_registry._tenant_states)

        try:
            # Create a tool
            @tool(name="clearable_tool")
            async def clearable_function():
                """Fixture clearable function."""
                return "clearable"

            # Verify tool is registered
            assert tool_registry.get_tool("clearable_tool") is not None

            # Clear registry
            tool_registry.clear()

            # Verify tool is gone
            assert tool_registry.get_tool("clearable_tool") is None
        finally:
            tool_registry._tools_by_name.clear()
            tool_registry._tools_by_name.update(original_tools_by_name)
            tool_registry._tools_by_id.clear()
            tool_registry._tools_by_id.update(original_tools_by_id)
            tool_registry._sub_agent_evictability.clear()
            tool_registry._sub_agent_evictability.update(original_sub_agent_evictability)
            tool_registry._tenant_states.clear()
            tool_registry._tenant_states.update(original_tenant_states)


class TestAgentToolRegistration:
    """Test tool registration with agents."""

    def test_agent_tool_registration(self, full_test_environment, test_assertions):  # noqa: ARG002
        """Test registering tools with an agent."""

        @tool(name="agent_test_tool")
        async def agent_function():
            """Agent test tool."""
            return "agent_result"

        agent = Agent(name="ToolTestAgent")
        tool_instance = create_unique_tool_copy(agent_function)

        # Register tool with agent
        agent.register_tool(tool_instance)

        # Verify registration
        assert agent.tool_manager.has_tool_id(tool_instance.id)
        test_assertions.assert_service_registered("llm_service")

    def test_agent_tool_listing(self, full_test_environment):  # noqa: ARG002
        """Test listing tools registered with an agent."""

        @tool(name="listable_tool_1")
        async def listable_function_1():
            """Fixture listable function 1."""
            return "result_1"

        @tool(name="listable_tool_2")
        async def listable_function_2():
            """Fixture listable function 2."""
            return "result_2"

        agent = Agent(name="ListingTestAgent")

        # Register multiple tools
        tool_1 = create_unique_tool_copy(listable_function_1)
        tool_2 = create_unique_tool_copy(listable_function_2)
        agent.register_tool(tool_1)
        agent.register_tool(tool_2)

        agent_tools = agent.list_tools()

        # The list_tools method returns tool names
        assert tool_1.name in agent_tools
        assert tool_2.name in agent_tools

    @pytest.mark.asyncio
    async def test_agent_tool_execution(self, full_test_environment):  # noqa: ARG002
        """Test executing tools through an agent."""

        @tool(name="executable_agent_tool")
        async def executable_agent_function(input_value: str):
            """Executable agent tool."""
            return f"Agent processed: {input_value}"

        agent = Agent(name="ExecutionTestAgent")
        tool_instance = create_unique_tool_copy(executable_agent_function)
        agent.register_tool(tool_instance)

        events = [event async for event in execute_agent_tool(agent, tool_instance.name, {"input_value": "test"})]

        assert not any(event.type == EventType.ERROR for event in events)
        assert [event.content["result"] for event in events if event.type == EventType.END] == ["Agent processed: test"]

    def test_agent_tool_access_methods(self, full_test_environment):  # noqa: ARG002
        """Test different ways to access agent tools."""

        @tool(name="accessible_tool")
        async def accessible_function():
            """Fixture accessible function."""
            return "accessible"

        agent = Agent(name="AccessTestAgent")
        tool_instance = create_unique_tool_copy(accessible_function)
        agent.register_tool(tool_instance)

        # Test has_tool_id method
        assert agent.tool_manager.has_tool_id(tool_instance.id)

        # Test get_tools method (returns tool objects)
        tool_objects = agent.get_tools()
        tool_names_from_objects = [t.name for t in tool_objects if hasattr(t, "name")]
        assert tool_instance.name in tool_names_from_objects


def test_a_removed_tool_is_gone_after_its_catalog_id_was_bound() -> None:
    """Fails when removing a tool whose ID changed since it was registered leaves it in the agent's catalog."""
    manager = ToolManager("catalog-agent")
    registered = Tool(name="late_bound", description="Bound late.", func=lambda: None)
    manager.register_tool(registered)
    registered.bind_catalog_id("5b0c9a52-6a7c-4a44-9a53-0f3f0a4f3c11")

    assert manager.remove_tool("late_bound")

    assert manager.list_tools(format="names") == []


def test_tenant_copies_share_the_definition_built_for_the_registered_tool() -> None:
    """Fails when every agent build generates a code tool's schemas again for its own copies."""
    registered = Tool(name="shared_schema", description="Shares its schema.", func=lambda: None)

    first, second = registered.with_catalog_id("row-1"), registered.with_catalog_id("row-2")

    assert first.get_tool_definition() is second.get_tool_definition() is registered.get_tool_definition()
    locked = frozenset({"missing"})
    assert first.parameters_schema_without(locked) is second.parameters_schema_without(locked)


def test_launch_budget_remains_configurable_but_is_never_a_model_argument():
    from agentflow_core.bundled.tools.internal.eval_improvement import launch_eval_run

    launch = launch_eval_run.get()
    manager = ToolManager("EvalImproverAgent")
    manager.register_tool(launch)
    [definition] = manager.get_openai_tools()
    properties = definition["function"]["parameters"]["properties"]
    assert "auto_approve_budget_usd" not in properties
    assert "max_cost_usd" in properties
    assert launch.validate_argument_value("auto_approve_budget_usd", "0.50") == "0.50"
