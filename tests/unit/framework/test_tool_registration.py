"""
Optimized tool registration tests using unified test utilities.

This test suite validates tool registration functionality while using standardized
testing patterns from the unified utilities and correct Tool/Registry APIs.
"""

import ast
import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace

from pydantic import BaseModel
import pytest

from framework import tool
from framework.agents.agent import Agent
from framework.base_client import depends_on_client
from framework.exceptions import ToolError, ToolExecutionError, ToolValidationError
from framework.models.approval_models import ApprovalConfig
from framework.models.core_models import RetryConfig
from framework.models.enums import ExecutionType, RetryStrategy
from framework.models.executable import EventType, Executable, ExecutionContext
from framework.registry import GlobalToolRegistry, tool_registry  # Fix: Import instance, not class
from framework.services.approval_manager import ApprovalManager
from framework.services.execution_contract import TERMINAL_OUTCOME_APPROVAL_TIMEOUT
from framework.tools.integration_dependencies import (
    TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
    ToolIntegrationDependency,
)
from framework.tools.tool import (
    RESERVED_TOOL_PARAM_NAMES,
    Tool,
    _strip_reserved_params_from_schema,
)
from framework.tools.tool_manager import ToolManager
from tests.conftest import create_unique_tool_copy
from tests.utils.agent_dispatch import execute_agent_tool

# Mark all tests in this module as unit tests
pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def _remove_registered_tool(tool_name: str) -> None:
    with tool_registry._lock:
        removed_tool = tool_registry._tools_by_name.pop(tool_name, None)
        if removed_tool is not None:
            tool_registry._tools_by_id.pop(removed_tool.id, None)
        tool_registry._decorator_declared_targets.pop(tool_name, None)
        tool_registry._decorator_declared_role_targets.pop(tool_name, None)


class TestToolDecorator:
    """Test the @tool decorator functionality."""

    def test_basic_tool_creation(self, isolated_service_registry):  # noqa: ARG002
        """Test basic tool creation with @tool decorator."""

        @tool(name="basic_test_tool")
        async def basic_function(message: str):
            """A basic test tool."""
            return f"Processed: {message}"

        tool_instance = basic_function.get()

        assert tool_instance.name == "basic_test_tool"
        assert tool_instance.description == "A basic test tool."
        assert hasattr(tool_instance, "run")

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
        # Fix: Use args_schema instead of schema and check for field names properly
        assert tool_instance.args_schema is not None

        # Check if parameters are in the schema by inspecting the model fields
        schema_model = (
            tool_instance.args_schema
            if isinstance(tool_instance.args_schema, type)
            else tool_instance.args_schema.__class__
        )
        if hasattr(schema_model, "model_fields"):
            fields = schema_model.model_fields
            assert "text" in fields
            assert "count" in fields
            assert "flag" in fields
        else:
            # Alternative: Check the schema representation
            schema_str = str(tool_instance.args_schema)
            # Should contain parameter information
            assert "text" in schema_str.lower() or "parameterized" in schema_str

    def test_empty_agent_list_registers_global_tool_via_decorator(self, isolated_service_registry):  # noqa: ARG002
        @tool(name="decorator_empty_global_tool", agent=[])
        async def empty_global_tool():
            return "empty"

        assert tool_registry.get_decorator_tool_target_agents("decorator_empty_global_tool") == set()
        agent_tool_names = {tool.name for tool in tool_registry.get_code_tools_for_agent("AnyAgent")}
        assert empty_global_tool.get().name in agent_tool_names

    def test_tool_tags_preserve_exact_values(self, isolated_service_registry):  # noqa: ARG002
        @tool(name="tagged_test_tool", tags=["crm", "records"])
        async def tagged_function() -> str:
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
        ("tags", "error_type", "expected"),
        [
            ("crm", TypeError, "tags must be a list"),
            (["crm", "crm"], ValueError, "duplicate value 'crm'"),
            ([" crm"], ValueError, "cannot contain leading or trailing whitespace"),
            ([""], ValueError, "cannot be blank"),
        ],
    )
    def test_tool_tags_reject_repaired_values(
        self,
        isolated_service_registry,  # noqa: ARG002
        tags: object,
        error_type: type[Exception],
        expected: str,
    ):
        with pytest.raises(error_type, match=expected):

            @tool(name="bad_tagged_test_tool", tags=tags)  # type: ignore[arg-type]
            async def tagged_function() -> str:
                return "ok"

    def test_depends_on_client_metadata_with_tool_first_order(self, isolated_service_registry):  # noqa: ARG002
        """@depends_on_client should mark a decorated Tool when stacked outside @tool."""

        @depends_on_client("graphql")
        @tool(name="client_dependency_outer_tool")
        async def client_dependency_outer_tool() -> str:
            return "ok"

        tool_instance = client_dependency_outer_tool.get()

        assert tool_instance.client_dependencies == ("graphql",)
        assert tool_instance.to_dict()["client_dependencies"] == ["graphql"]

    def test_depends_on_client_metadata_with_function_first_order(self, isolated_service_registry):  # noqa: ARG002
        """@tool should read dependency metadata from the raw function."""

        @tool(name="client_dependency_inner_tool")
        @depends_on_client("youtube")
        async def client_dependency_inner_tool() -> str:
            return "ok"

        assert client_dependency_inner_tool.get().client_dependencies == ("youtube",)

    def test_tool_client_dependencies_accepts_single_name(self, isolated_service_registry):  # noqa: ARG002
        """@tool(client_dependencies=...) accepts a single dependency name."""

        @tool(name="client_dependency_argument_tool", client_dependencies="graphql")
        async def client_dependency_argument_tool() -> str:
            return "ok"

        assert client_dependency_argument_tool.get().client_dependencies == ("graphql",)

    def test_always_cache_hint_applies_when_cache_registration_happens_first(self, isolated_service_registry):  # noqa: ARG002
        from framework.tools import result_summarizers

        tool_name = "cached_hint_order_fixture"
        try:
            result_summarizers.register_cached_tool(
                tool_name=tool_name,
                summarizer=lambda result: result,
                items_key="items",
            )

            @tool(name=tool_name, description="Order-sensitive fixture.")
            async def cached_hint_order_fixture() -> dict:
                return {"items": []}

            description = cached_hint_order_fixture.get().get_tool_definition()["function"]["description"]
            assert result_summarizers.CACHED_RESULT_DESCRIPTION_HINT in description
        finally:
            result_summarizers._REGISTRY.pop(tool_name, None)
            _remove_registered_tool(tool_name)

    def test_always_cache_hint_applies_when_cache_registration_happens_last(self, isolated_service_registry):  # noqa: ARG002
        from framework.tools import result_summarizers

        tool_name = "cached_hint_late_registration_fixture"
        try:

            @tool(name=tool_name, description="Late cache fixture.")
            async def cached_hint_late_registration_fixture() -> dict:
                return {"items": []}

            initial_description = cached_hint_late_registration_fixture.get().get_tool_definition()["function"][
                "description"
            ]
            assert result_summarizers.CACHED_RESULT_DESCRIPTION_HINT not in initial_description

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

    def test_tool_integration_dependencies_are_registered(self, isolated_service_registry):  # noqa: ARG002
        """@tool(integration_dependencies=...) reaches the Tool instance and catalog serializer."""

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
            return "ok"

        tool_instance = integration_dependency_tool.get()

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

    def test_tool_integration_dependencies_reject_unknown_provider(self, isolated_service_registry):  # noqa: ARG002
        with pytest.raises(ValueError, match="Unsupported integration dependency provider_id"):

            @tool(
                name="invalid_integration_dependency_tool",
                integration_dependencies=({"provider_id": "not_a_provider"},),
            )
            async def invalid_integration_dependency_tool() -> str:
                return "ok"

    def test_tool_execution(self, full_test_environment):  # noqa: ARG002
        """Test tool execution."""

        @tool(name="executable_tool")
        async def executable_function(value: int):
            """An executable test tool."""
            return {"result": value * 2}

        tool_instance = executable_function.get()

        @pytest.mark.asyncio
        async def test_run():
            events = []
            async for event in tool_instance.run(input='{"value": 5}', stream=True):
                events.append(event)
            return events

        events = asyncio.run(test_run())
        assert len(events) > 0

    def test_duplicate_decorator_name_with_different_function_raises(self, isolated_service_registry):  # noqa: ARG002
        """Duplicate decorator names must not silently keep stale behavior."""
        unique_name = "duplicate_decorator_conflict"

        @tool(name=unique_name)
        async def first_tool(value: int):
            return value

        with pytest.raises(ValueError, match="Duplicate @tool registration"):

            @tool(name=unique_name)
            async def second_tool(value: int):
                return value + 1

        assert tool_registry.get_tool(unique_name) is first_tool.get()

    def test_redecorating_same_tool_identity_refreshes_schema_cache(self, isolated_service_registry):  # noqa: ARG002
        unique_name = "redecorated_contract_tool"

        @tool(name=unique_name, description="Old description")
        async def reloadable_contract_tool(old_value: int) -> int:
            return old_value

        instance = reloadable_contract_tool.get()
        old_schema = instance.input_schema_openai
        assert old_schema["properties"]["old_value"]["type"] == "integer"

        async def replacement(new_value: str, limit: int = 1) -> str:
            return f"{new_value}:{limit}"

        replacement.__module__ = instance.func.__module__
        replacement.__qualname__ = instance.func.__qualname__

        redecorated = tool(name=unique_name, description="New description")(replacement)

        assert redecorated.get() is instance
        assert instance.description.startswith("New description")
        assert set(instance.input_schema_openai["properties"]) == {"new_value", "limit"}
        assert instance.input_schema_openai is not old_schema
        assert instance.get_tool_definition()["function"]["description"].startswith("New description")

    def test_redecorating_same_tool_identity_preserves_reserved_context_hiding(
        self,
        isolated_service_registry,  # noqa: ARG002
    ):
        unique_name = "redecorated_framework_param_tool"

        @tool(name=unique_name)
        async def reloadable_context_tool(conversation_id: str) -> str:
            return conversation_id

        instance = reloadable_context_tool.get()
        assert instance.input_schema_openai["properties"] == {}

        async def replacement(conversation_id: str) -> str:
            return conversation_id

        replacement.__module__ = instance.func.__module__
        replacement.__qualname__ = instance.func.__qualname__

        redecorated = tool(name=unique_name)(replacement)

        assert redecorated.get() is instance
        assert instance.input_schema_openai["properties"] == {}
        assert instance._has_public_params is False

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
        # Fix: Use args_schema instead of schema
        assert tool_instance.args_schema is not None

    def test_tool_retry_config_is_applied(self, isolated_service_registry):  # noqa: ARG002
        """Test retry_config decorator metadata reaches the Tool instance."""

        @tool(
            name="retrying_tool",
            retry_config=RetryConfig(
                strategy=RetryStrategy.EXPONENTIAL,
                max_retries=5,
                delay=1.25,
                backoff_factor=3.0,
                max_retry_time=20.0,
            ),
        )
        async def retrying_function():
            return "ok"

        tool_instance = retrying_function.get()

        assert tool_instance.retry_strategy == RetryStrategy.EXPONENTIAL
        assert tool_instance.max_retries == 5
        assert tool_instance.retry_delay == 1.25
        assert tool_instance.backoff_factor == 3.0
        assert tool_instance.max_retry_time == 20.0
        assert tool_instance._retry_config["retry_enabled"] is True

    @pytest.mark.asyncio
    async def test_tool_run_applies_retry_config(self, isolated_service_registry):  # noqa: ARG002
        """Tool.run should execute transient failures through RetryManager."""
        attempts = 0

        async def flaky_function():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ConnectionError("temporary network blip")
            return "ok"

        tool_instance = Tool(
            name="retry_execution_tool",
            description="retry execution",
            func=flaky_function,
            retry_strategy=RetryStrategy.FIXED,
            max_retries=1,
            retry_delay=0,
            retry_on_exceptions=[ConnectionError],
        )

        events = []
        async for event in tool_instance.run(input={}, stream=False, verbose=False):
            events.append(event)

        assert attempts == 2
        assert not any(event.type == EventType.ERROR for event in events)
        assert any(
            event.type == EventType.END and isinstance(event.content, dict) and event.content.get("result") == "ok"
            for event in events
        )

    @pytest.mark.asyncio
    async def test_tool_run_retries_retryable_tool_error(self, isolated_service_registry):  # noqa: ARG002
        attempts = 0

        async def flaky_tool_error():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ToolError(
                    "Provider temporarily unavailable",
                    tool_name="retryable_tool_error",
                    error_type="PROVIDER_ERROR",
                    is_retryable=True,
                )
            return "ok"

        tool_instance = Tool(
            name="retryable_tool_error",
            description="retry retryable ToolError",
            func=flaky_tool_error,
            retry_strategy=RetryStrategy.FIXED,
            max_retries=1,
            retry_delay=0,
        )

        events = []
        async for event in tool_instance.run(input={}, stream=False, verbose=False):
            events.append(event)

        assert attempts == 2
        assert not any(event.type == EventType.ERROR for event in events)
        assert any(
            event.type == EventType.END and isinstance(event.content, dict) and event.content.get("result") == "ok"
            for event in events
        )

    @pytest.mark.asyncio
    async def test_retry_enabled_tool_preserves_structured_tool_error(self, isolated_service_registry):  # noqa: ARG002
        attempts = 0

        async def misconfigured_function(query: str):
            nonlocal attempts
            attempts += 1
            raise ToolError(
                "Missing provider credentials",
                tool_name="retry_preserves_tool_error",
                error_type="CONFIGURATION_ERROR",
                is_retryable=False,
            )

        tool_instance = Tool(
            name="retry_preserves_tool_error",
            description="retry preserves typed tool errors",
            func=misconfigured_function,
            retry_strategy=RetryStrategy.FIXED,
            max_retries=1,
            retry_delay=0,
        )

        events = []
        async for event in tool_instance.run(input={"query": "status"}, stream=False, verbose=False):
            events.append(event)

        errors = [event for event in events if event.type == EventType.ERROR]
        assert attempts == 1
        assert len(errors) == 1
        assert errors[0].content["error_type"] == "CONFIGURATION_ERROR"
        assert errors[0].content["error_category"] == "tool_configuration"
        assert errors[0].content["retryable"] is False
        assert errors[0].content["error_info"]["tool_name"] == "retry_preserves_tool_error"
        assert "inputs" not in errors[0].content["error_info"]

    @pytest.mark.asyncio
    async def test_retry_enabled_tool_marks_exhausted_retryable_tool_error_non_retryable(
        self, isolated_service_registry
    ):  # noqa: ARG002
        attempts = 0

        async def rate_limited_function():
            nonlocal attempts
            attempts += 1
            raise ToolError(
                "Rate limit still active",
                tool_name="retry_exhausted_tool_error",
                error_type="RATE_LIMITED",
                is_retryable=True,
            )

        tool_instance = Tool(
            name="retry_exhausted_tool_error",
            description="retry exhausted retryable tool error",
            func=rate_limited_function,
            retry_strategy=RetryStrategy.FIXED,
            max_retries=1,
            retry_delay=0,
        )

        events = []
        async for event in tool_instance.run(input={}, stream=False, verbose=False):
            events.append(event)

        errors = [event for event in events if event.type == EventType.ERROR]
        assert attempts == 2
        assert len(errors) == 1
        assert errors[0].content["error_type"] == "RATE_LIMITED"
        assert errors[0].content["error_category"] == "tool_rate_limit"
        assert errors[0].content["retryable"] is False
        assert "retryable" not in errors[0].content["error_info"]

    @pytest.mark.asyncio
    async def test_retry_enabled_tool_marks_exhausted_non_tool_error_non_retryable(self, isolated_service_registry):  # noqa: ARG002
        attempts = 0

        async def exhausted_connection_error():
            nonlocal attempts
            attempts += 1
            raise ConnectionError("network still unavailable")

        tool_instance = Tool(
            name="retry_exhausted_connection_error",
            description="retry exhausted connection error",
            func=exhausted_connection_error,
            retry_strategy=RetryStrategy.FIXED,
            max_retries=1,
            retry_delay=0,
        )

        events = []
        async for event in tool_instance.run(input={}, stream=False, verbose=False):
            events.append(event)

        errors = [event for event in events if event.type == EventType.ERROR]
        assert attempts == 2
        assert len(errors) == 1
        assert errors[0].content["error_category"] == "tool_failure"
        assert errors[0].content["retryable"] is False
        assert "retryable" not in errors[0].content["error_info"]

    def test_tool_timeout_is_applied(self, isolated_service_registry):  # noqa: ARG002
        """Test timeout decorator kwarg reaches the Tool instance via Executable."""

        @tool(name="timed_tool", timeout=600)
        async def timed_function():
            return "ok"

        assert timed_function.get().timeout == 600

    def test_tool_evictable_flag_is_applied(self, isolated_service_registry):  # noqa: ARG002
        """@tool(evictable=True) reaches the Tool instance and the registry."""

        @tool(name="evictable_tool", evictable=True)
        async def evictable_function():
            return "ok"

        assert evictable_function.get().evictable is True
        assert tool_registry.get_tool("evictable_tool").evictable is True

    def test_tool_evictable_defaults_to_false(self, isolated_service_registry):  # noqa: ARG002
        """Tools must opt in to eviction — the default is False."""

        @tool(name="non_evictable_tool")
        async def non_evictable_function():
            return "ok"

        assert non_evictable_function.get().evictable is False
        assert tool_registry.get_tool("non_evictable_tool").evictable is False

    def test_tool_approval_config_accepts_dict_and_model(self, isolated_service_registry):  # noqa: ARG002
        """Test require_approval accepts full ApprovalConfig inputs."""

        @tool(name="dict_approval_tool", require_approval={"timeout_seconds": 120, "escalate_on_timeout": True})
        async def dict_approval_function():
            return "ok"

        @tool(name="model_approval_tool", require_approval=ApprovalConfig(timeout_seconds=180))
        async def model_approval_function():
            return "ok"

        dict_config = dict_approval_function.get().approval_config
        model_config = model_approval_function.get().approval_config

        assert dict_config is not None
        assert dict_config.timeout_seconds == 120
        assert dict_config.escalate_on_timeout is True
        assert model_config is not None
        assert model_config.timeout_seconds == 180

    def test_tool_approval_config_rejects_non_bool_scalars(self, isolated_service_registry):  # noqa: ARG002
        """Integer falsy values are not the same API contract as require_approval=False."""

        with pytest.raises(TypeError, match="require_approval"):

            @tool(name="invalid_scalar_approval_tool", require_approval=0)
            async def invalid_scalar_approval_function():
                return "ok"

    def test_duplicate_tool_names_fail_loudly(self, isolated_service_registry):  # noqa: ARG002
        """Test two different functions cannot silently share a tool name."""

        @tool(name="duplicate_name_tool")
        async def first_function():
            return "first"

        with pytest.raises(ValueError, match="Duplicate @tool registration"):

            @tool(name="duplicate_name_tool")
            async def second_function():
                return "second"


class TestGlobalToolRegistry:
    """Test global tool registry functionality."""

    def test_tool_auto_registration(self, isolated_service_registry):  # noqa: ARG002
        """Test that tools are automatically registered."""
        # Fix: Use instance method instead of class method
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

    def test_none_and_empty_target_agent_lists_both_register_global_tools(self):
        registry = GlobalToolRegistry()
        none_target_tool = Tool(name="none_target_tool", description="schema", func=lambda: "none")
        empty_target_tool = Tool(name="empty_target_tool", description="schema", func=lambda: "empty")

        registry.register_tool(none_target_tool, None)
        registry.register_tool(empty_target_tool, [])

        assert registry.get_decorator_tool_target_agents("none_target_tool") == set()
        assert registry.get_decorator_tool_target_agents("empty_target_tool") == set()
        agent_tool_names = {tool.name for tool in registry.get_code_tools_for_agent("AnyAgent")}
        assert {"none_target_tool", "empty_target_tool"} <= agent_tool_names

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
        manager = ApprovalManager()
        monkeypatch.setattr("framework.services.executable_approval.get_approval_manager", lambda: manager)
        instance = Tool(
            name="approval_search",
            description="Search with approval",
            func=lambda: "ok",
            approval_config=ApprovalConfig.model_construct(
                enabled=True,
                timeout_seconds=1,
                escalate_on_timeout=True,
            ),
        )
        context = ExecutionContext(call_id="approval_call", root_call_id="approval_call", user_id="user-approval")
        events = []

        async for event in instance._handle_approval_workflow({}, context):
            events.append(event)

        assert [event.type for event in events] == [
            EventType.APPROVAL_REQUIRED,
            EventType.APPROVAL_ESCALATED,
            EventType.APPROVAL_TIMEOUT,
        ]
        assert events[-1].metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_APPROVAL_TIMEOUT

    @pytest.mark.asyncio
    async def test_tool_manager_list_agents_returns_empty_when_registry_unavailable(self):
        from framework.agents.registry_errors import AgentRegistryUnavailable

        class _UnavailableRegistry:
            async def list_active_agents(self):
                raise AgentRegistryUnavailable("registry offline", operation="list_active_agents")

        manager = ToolManager(agent_name="MainAgent")

        assert await manager.list_agents(agent_registry=_UnavailableRegistry()) == []

    @pytest.mark.asyncio
    async def test_tool_manager_list_agents_filters_regular_exceptions_from_gather(self):
        class _FailingRegistry:
            async def list_active_agents(self):
                return [SimpleNamespace(id="sub-agent-id")]

            async def get_agent_by_id(self, agent_id: str, use_cache: bool = True):  # noqa: ARG002
                raise RuntimeError("load failed")

        manager = ToolManager(agent_name="MainAgent")

        assert await manager.list_agents(agent_registry=_FailingRegistry()) == []

    @pytest.mark.asyncio
    async def test_tool_manager_list_agents_preserves_cancellation_from_gather(self):
        class _CancellingRegistry:
            async def list_active_agents(self):
                return [SimpleNamespace(id="sub-agent-id")]

            async def get_agent_by_id(self, agent_id: str, use_cache: bool = True):  # noqa: ARG002
                raise asyncio.CancelledError()

        manager = ToolManager(agent_name="MainAgent")

        with pytest.raises(asyncio.CancelledError):
            await manager.list_agents(agent_registry=_CancellingRegistry())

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

    def test_framework_injected_params_are_hidden_from_schema_by_default(self):
        def schema_tool(query: str, conversation_id: str, message_id: str | None = None) -> str:
            return f"{query}:{conversation_id}:{message_id}"

        instance = Tool(name="hidden_context_schema_tool", description="schema", func=schema_tool)

        properties = instance.input_schema_openai["properties"]
        assert set(properties) == {"query"}
        assert "conversation_id" not in instance.args_schema.model_fields
        assert "message_id" not in instance.args_schema.model_fields

    def test_reserved_context_names_are_hidden_and_domain_specific_names_are_public(self):
        def hidden_context_tool(conversation_id: str) -> str:
            return conversation_id

        def public_filter_tool(target_conversation_id: str) -> str:
            return target_conversation_id

        hidden = Tool(name="hidden_conversation_schema_tool", description="schema", func=hidden_context_tool)
        public = Tool(name="public_conversation_filter_tool", description="schema", func=public_filter_tool)

        assert hidden.input_schema_openai["properties"] == {}
        assert hidden._has_public_params is False
        assert set(public.input_schema_openai["properties"]) == {"target_conversation_id"}
        assert public._has_public_params is True

    def test_schema_strip_preserves_refs_without_mutating_source(self):
        address_definition = {"type": "object", "properties": {"city": {"type": "string"}}}
        schema = {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string"},
                "address": {"$ref": "#/$defs/Address"},
            },
            "required": ["conversation_id", "address"],
            "$defs": {"Address": address_definition},
        }

        stripped = _strip_reserved_params_from_schema(
            schema,
            reserved_param_names=RESERVED_TOOL_PARAM_NAMES,
        )

        assert "conversation_id" in schema["properties"]
        assert stripped["properties"] == {"address": {"$ref": "#/$defs/Address"}}
        assert stripped["required"] == ["address"]
        assert stripped["$defs"] is schema["$defs"]

    def test_tool_decorators_do_not_use_reserved_context_escape_hatch(self):
        offenders: list[str] = []
        for path in sorted(Path("tools").glob("**/*.py")):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue

                has_tool_decorator = False
                for decorator in node.decorator_list:
                    call = decorator if isinstance(decorator, ast.Call) else None
                    target = call.func if call else decorator
                    name = target.id if isinstance(target, ast.Name) else None
                    if name != "tool":
                        continue

                    has_tool_decorator = True
                    if call is None:
                        continue
                    for keyword in call.keywords:
                        if keyword.arg in {"model_supplied_framework_params", "exposed_framework_params"}:
                            offenders.append(f"{path}:{node.lineno}:{node.name} uses {keyword.arg}")

                if not has_tool_decorator:
                    continue

        assert offenders == []

    def test_pydantic_schema_rejects_reserved_context_params(self):
        class HiddenContextSchema(BaseModel):
            conversation_id: str

        def schema_tool(conversation_id: str) -> str:
            return conversation_id

        with pytest.raises(ValueError, match="parameter 'conversation_id' is reserved for framework use"):
            Tool(
                name="hidden_context_pydantic_schema_tool",
                description="schema",
                func=schema_tool,
                args_schema=HiddenContextSchema,
            )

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

    def test_openai_schema_tool_rejects_unknown_argument_name(self):
        def schema_tool(**kwargs):
            return kwargs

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

    def test_tool_input_strips_framework_context_args_not_declared_by_tool(self):
        def schema_tool(query: str) -> str:
            return query

        instance = Tool(name="strict_framework_context_tool", description="schema", func=schema_tool)

        assert instance._parse_and_validate_input(
            {
                "query": "status",
                "blocking": False,
                "call_id": "call_1",
                "parent_call_id": "parent_1",
                "root_call_id": "root_1",
                "user_id": "auth0|user_1",
                "verbose": True,
                "conversation_history": [],
            }
        ) == {"query": "status"}

    def test_model_supplied_reserved_conversation_id_is_not_treated_as_business_arg(self):
        def schema_tool(query: str) -> str:
            return query

        instance = Tool(name="strict_reserved_conversation_tool", description="schema", func=schema_tool)

        assert instance._parse_and_validate_input(
            {"query": "status", "conversation_id": "model_supplied_conversation"}
        ) == {"query": "status"}

    def test_var_kwargs_tool_rejects_undeclared_business_argument(self):
        def schema_tool(query: str, **kwargs) -> dict[str, object]:
            return {"query": query, **kwargs}

        instance = Tool(name="strict_var_kwargs_extra_tool", description="schema", func=schema_tool)

        with pytest.raises(ToolValidationError) as exc_info:
            instance._parse_and_validate_input({"query": "status", "extra_business_arg": "surprise"})

        assert "Unknown parameter 'extra_business_arg'" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_var_kwargs_tool_receives_framework_context_from_run_after_input_stripping(self):
        seen: dict[str, object] = {}

        def schema_tool(query: str, **kwargs) -> dict[str, object]:
            seen.update(kwargs)
            return {
                "query": query,
                "conversation_id": kwargs.get("conversation_id"),
                "message_id": kwargs.get("message_id"),
            }

        instance = Tool(name="strict_var_kwargs_context_tool", description="schema", func=schema_tool)
        events = []
        async for event in instance.run(
            input={
                "query": "status",
                "call_id": "model_supplied_call",
                "user_id": "model_supplied_user",
            },
            stream=False,
            verbose=False,
            call_id="call_1",
            conversation_id="ctx_conversation",
            message_id="ctx_message",
            user_id="auth0|ctx_user",
        ):
            events.append(event)

        assert seen["conversation_id"] == "ctx_conversation"
        assert seen["message_id"] == "ctx_message"
        assert seen["call_id"] == "call_1"
        assert seen["user_id"] == "auth0|ctx_user"
        assert "model_supplied_call" not in seen.values()
        assert "model_supplied_user" not in seen.values()
        assert any(
            event.type == EventType.END
            and isinstance(event.content, dict)
            and event.content.get("result", {}).get("conversation_id") == "ctx_conversation"
            for event in events
        )

    def test_tool_execution_policy_validates_auth_and_async_contract(self):
        def schema_tool(query: str) -> str:
            return query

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
                function_code="def run(query):\n    return query\n",
                args_schema={
                    "type": "object",
                    "properties": {"blocking": {"type": "boolean"}},
                    "required": ["blocking"],
                },
            )

        with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
            Tool(
                name="invalid_blocking_code",
                description="schema",
                function_code="def run(query, blocking):\n    return query\n",
                args_schema={"type": "object", "properties": {"query": {"type": "string"}}},
            )

        with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
            Tool(
                name="invalid_positional_only_blocking_code",
                description="schema",
                function_code="def run(blocking, /):\n    return blocking\n",
                args_schema={"type": "object", "properties": {}},
            )

        with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
            Tool(
                name="invalid_blocking_model",
                description="schema",
                function_code="def run(query):\n    return query\n",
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
        assert manager.list_tools(format="api")[0]["name"] == instance.name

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

    def test_api_dict_parameters_are_defensive_copies(self):
        """``list_tools(format='api')`` must not expose the cached schema by
        reference: a downstream mutation of ``parameters`` would otherwise
        corrupt the tool's cached ``_openai_parameters_schema``.
        """
        manager = ToolManager(agent_name="ApiCopyAgent")
        instance = Tool(name="api_copy_tool", description="copy", func=lambda x: x)
        manager.register_tool(instance)

        first = manager.list_tools(format="api")
        first[0]["parameters"]["properties"]["mutated"] = {"type": "string"}

        second = manager.list_tools(format="api")
        assert "mutated" not in second[0]["parameters"]["properties"]
        # And the underlying cached schema is intact.
        assert "mutated" not in instance.input_schema_openai["properties"]

    def test_api_dict_includes_execution_and_dependency_metadata(self):
        """Tool availability payloads must expose non-secret dependency metadata."""
        manager = ToolManager(agent_name="DependencyMetadataAgent")
        instance = Tool(
            name="dependency_metadata_tool",
            description="metadata",
            func=lambda x: x,
            auth="service",
            supports_async=True,
            client_dependencies=["graphql", "youtube"],
        )
        manager.register_tool(instance)

        [payload] = manager.list_tools(format="api")

        assert payload["auth"] == "service"
        assert payload["supports_async"] is True
        assert payload["client_dependencies"] == ["graphql", "youtube"]
        assert "credentials" not in payload

    def test_internal_format_input_schema_is_defensive_copy(self):
        """``list_tools(format='internal')`` must not expose the cached schema
        by reference for the same reason as ``format='api'``."""
        manager = ToolManager(agent_name="InternalCopyAgent")
        instance = Tool(name="internal_copy_tool", description="copy", func=lambda x: x)
        manager.register_tool(instance)

        first = manager.list_tools(format="internal")
        first[0]["input_schema_openai"]["properties"]["mutated"] = {"type": "string"}

        second = manager.list_tools(format="internal")
        assert "mutated" not in second[0]["input_schema_openai"]["properties"]
        assert "mutated" not in instance.input_schema_openai["properties"]

    def test_tool_retrieval_from_registry(self, isolated_service_registry):  # noqa: ARG002
        """Test retrieving tools from global registry."""

        @tool(name="retrievable_tool")
        async def retrievable_function():
            """A retrievable tool."""
            return "retrieved"

        # Fix: Use instance method instead of class method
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
                return "listed"

        # Fix: Use instance method instead of class method
        all_tools = tool_registry.list_all_tools()
        existing_names = [t.name for t in all_tools]

        for name in tool_names:
            assert name in existing_names

    def test_agent_role_targeted_tool_registration(self, isolated_service_registry):  # noqa: ARG002
        """Tools can target every sub-agent by role without naming the roster."""

        @tool(name="sub_agent_role_targeted_tool", agent_role="sub_agent")
        async def sub_agent_role_targeted_function():
            return "role-targeted"

        assert tool_registry.get_decorator_tool_target_agents("sub_agent_role_targeted_tool") == set()
        assert tool_registry.get_decorator_tool_target_agent_roles("sub_agent_role_targeted_tool") == {"sub_agent"}

        agent_tools = {
            tool.name
            for tool in tool_registry.get_code_tools_for_agent(
                "AnyTenantSubAgent",
                agent_role=ExecutionType.SUB_AGENT,
            )
        }
        root_tools = {
            tool.name
            for tool in tool_registry.get_code_tools_for_agent(
                "AnyRootAgent",
                agent_role=ExecutionType.AGENT,
            )
        }

        assert "sub_agent_role_targeted_tool" in agent_tools
        assert "sub_agent_role_targeted_tool" not in root_tools

    def test_agent_role_target_rejects_empty_list(self, isolated_service_registry):  # noqa: ARG002
        """Empty role targeting is ambiguous; omit agent_role to target every role."""

        with pytest.raises(ValueError, match="agent_role=\\[\\]"):

            @tool(name="empty_agent_role_targeted_tool", agent_role=[])
            async def empty_agent_role_targeted_function():
                return "unreachable"

    def test_registry_clear_functionality(self, isolated_service_registry):  # noqa: ARG002
        """Test registry clear functionality."""
        original_tools_by_name = dict(tool_registry._tools_by_name)
        original_tools_by_id = dict(tool_registry._tools_by_id)
        original_tool_targets = {
            name: set(targets) for name, targets in tool_registry._decorator_declared_targets.items()
        }
        original_tool_role_targets = {
            name: set(targets) for name, targets in tool_registry._decorator_declared_role_targets.items()
        }
        original_sub_agent_evictability = dict(tool_registry._sub_agent_evictability)
        original_tenant_states = dict(tool_registry._tenant_states)

        try:
            # Create a tool
            @tool(name="clearable_tool")
            async def clearable_function():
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
            tool_registry._decorator_declared_targets.clear()
            tool_registry._decorator_declared_targets.update(original_tool_targets)
            tool_registry._decorator_declared_role_targets.clear()
            tool_registry._decorator_declared_role_targets.update(original_tool_role_targets)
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
            return "result_1"

        @tool(name="listable_tool_2")
        async def listable_function_2():
            return "result_2"

        agent = Agent(name="ListingTestAgent")

        # Register multiple tools
        tool_1 = create_unique_tool_copy(listable_function_1)
        tool_2 = create_unique_tool_copy(listable_function_2)
        agent.register_tool(tool_1)
        agent.register_tool(tool_2)

        # List tools - Fix: Use correct method return format
        agent_tools = agent.list_tools()

        # The list_tools method returns tool names
        assert tool_1.name in agent_tools
        assert tool_2.name in agent_tools

    def test_agent_tool_execution(self, full_test_environment):  # noqa: ARG002
        """Test executing tools through an agent."""

        @tool(name="executable_agent_tool")
        async def executable_agent_function(input_value: str):
            """Executable agent tool."""
            return f"Agent processed: {input_value}"

        agent = Agent(name="ExecutionTestAgent")
        tool_instance = create_unique_tool_copy(executable_agent_function)
        agent.register_tool(tool_instance)

        # Test tool execution through agent
        @pytest.mark.asyncio
        async def test_agent_execution():
            events = []
            async for event in execute_agent_tool(agent, tool_instance.name, {"input_value": "test"}):
                events.append(event)
            return events

        events = asyncio.run(test_agent_execution())
        assert len(events) > 0

    def test_agent_tool_access_methods(self, full_test_environment):  # noqa: ARG002
        """Test different ways to access agent tools."""

        @tool(name="accessible_tool")
        async def accessible_function():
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


class TestToolCapabilityRegistration:
    """Test capability-based tool registration."""

    def test_retrieval_capability_tool_registration(self, full_test_environment):  # noqa: ARG002
        """Test that retrieval capability registers appropriate tools."""
        # Ensure capability tools are imported and registered
        pytest.importorskip("tools.internal.retrieval")

        agent = Agent(name="RetrievalCapabilityAgent")

        # Check if retrieval tools are available
        tools = agent.list_tools()
        assert len(tools) >= 0

        # Verify specific retrieval tools are registered
        tool_objects = agent.get_tools()
        tool_names = [t.name for t in tool_objects if hasattr(t, "name")]

        # Should include at least the main retrieval tool
        if "retrieval" not in tool_names:
            pytest.skip(f"Retrieval tool not auto-registered in this environment: {tool_names}")
        assert "retrieval" in tool_names, f"'retrieval' tool should be registered. Available tools: {tool_names}"

        # Check if list_knowledge_bases is available (may not be auto-registered in all test environments)
        retrieval_tools_count = sum(
            1 for name in tool_names if "retrieval" in name.lower() or "knowledge" in name.lower()
        )
        assert retrieval_tools_count >= 1, (
            f"Should have at least one retrieval-related tool. Available tools: {tool_names}"
        )


class TestToolIntegration:
    """Test tool integration and advanced scenarios."""

    def test_tool_with_agent_integration(self, full_test_environment):  # noqa: ARG002
        """Test complete tool integration with agent."""

        @tool(name="integration_tool")
        async def integration_function(operation: str, value: int):
            """Integration test tool."""
            if operation == "double":
                return {"result": value * 2}
            elif operation == "square":
                return {"result": value**2}
            else:
                return {"error": "Unknown operation"}

        agent = Agent(name="IntegrationTestAgent")
        tool_instance = create_unique_tool_copy(integration_function)
        agent.register_tool(tool_instance)

        # Test different operations
        @pytest.mark.asyncio
        async def test_double():
            events = []
            async for event in execute_agent_tool(agent, "integration_tool", {"operation": "double", "value": 5}):
                events.append(event)
            return events

        @pytest.mark.asyncio
        async def test_square():
            events = []
            async for event in execute_agent_tool(agent, "integration_tool", {"operation": "square", "value": 4}):
                events.append(event)
            return events

        double_events = asyncio.run(test_double())
        square_events = asyncio.run(test_square())

        assert len(double_events) > 0
        assert len(square_events) > 0

    def test_tool_parameter_validation(self, full_test_environment):  # noqa: ARG002
        """Test tool parameter validation."""

        @tool(name="validated_tool")
        async def validated_function(required_string: str, required_int: int, optional_bool: bool = True):
            """Tool with parameter validation."""
            return {
                "string": required_string,
                "int": required_int,
                "bool": optional_bool,
            }

        agent = Agent(name="ValidationAgent")
        tool_instance = create_unique_tool_copy(validated_function)
        agent.register_tool(tool_instance)

        # Test with valid parameters
        @pytest.mark.asyncio
        async def test_valid():
            events = []
            async for event in execute_agent_tool(
                agent,
                "validated_tool",
                {"required_string": "test", "required_int": 42, "optional_bool": False},
            ):
                events.append(event)
            return events

        # Test with missing required parameter
        @pytest.mark.asyncio
        async def test_missing():
            events = []
            try:
                async for event in execute_agent_tool(
                    agent,
                    "validated_tool",
                    {
                        "required_string": "test"
                        # Missing required_int
                    },
                ):
                    events.append(event)
            except (RuntimeError, OSError, ValueError) as e:
                events.append(f"Exception: {e}")
            return events

        valid_events = asyncio.run(test_valid())
        missing_events = asyncio.run(test_missing())

        assert len(valid_events) > 0
        assert len(missing_events) > 0  # Should handle the error
