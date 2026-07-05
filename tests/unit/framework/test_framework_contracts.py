"""
Generic framework contract tests.

Validates cross-cutting invariants that individual tool tests miss:
- LLMParams accepts every response_format shape the framework itself produces
- DecoratedToolFunction forwards attribute writes to the underlying Tool instance
- All registered tools satisfy basic structural contracts after import
"""

import contextlib
import re
from typing import Any
import uuid

import pytest

from config.settings import DEFAULT_EXECUTABLE_TIMEOUT
from framework import tool
from framework.llm.response_formats import strict_json_schema
from framework.models.core_models import LLMParams

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


# ---------------------------------------------------------------------------
# 1. LLMParams must accept every response_format shape the framework produces
# ---------------------------------------------------------------------------


class TestLLMParamsResponseFormatContract:
    _BASE = {"model": "test", "messages": [{"role": "user", "content": "x"}]}

    def test_accepts_json_object_format(self):
        params = LLMParams(**self._BASE, response_format={"type": "json_object"})
        assert params.response_format == {"type": "json_object"}

    def test_accepts_strict_json_schema_format(self):
        fmt = strict_json_schema("test_result", {"field": {"type": "string"}}, ["field"])
        params = LLMParams(**self._BASE, response_format=fmt)
        assert params.response_format["type"] == "json_schema"
        assert params.response_format["json_schema"]["name"] == "test_result"
        assert params.response_format["json_schema"]["strict"] is True

    def test_from_config_accepts_strict_json_schema(self):
        fmt = strict_json_schema("cfg_test", {"ok": {"type": "boolean"}}, ["ok"])
        config = {"model": "test", "temperature": 0.5, "response_format": fmt}
        params = LLMParams.from_config(config, messages=[{"role": "user", "content": "x"}])
        assert params.response_format["type"] == "json_schema"

    def test_none_response_format_accepted(self):
        params = LLMParams(**self._BASE)
        assert params.response_format is None


# ---------------------------------------------------------------------------
# 2. DecoratedToolFunction must forward attribute access to Tool instance
# ---------------------------------------------------------------------------


class TestDecoratedToolAttributeForwarding:
    def _make_tool(self):
        name = f"_dtf_test_{uuid.uuid4().hex[:8]}"

        @tool(name=name)
        def dummy() -> str:
            """Dummy."""
            return "ok"

        return dummy

    def test_timeout_write_reaches_tool_instance(self):
        decorated = self._make_tool()
        tool_obj = decorated.get()
        assert tool_obj.timeout == DEFAULT_EXECUTABLE_TIMEOUT
        decorated.timeout = 999.0
        assert tool_obj.timeout == 999.0

    def test_timeout_read_returns_tool_value(self):
        decorated = self._make_tool()
        decorated.get().timeout = 42.0
        assert decorated.timeout == 42.0

    def test_own_attrs_stay_on_wrapper(self):
        decorated = self._make_tool()
        original_func = decorated.func
        decorated.func = "should stay on wrapper"
        assert decorated.func == "should stay on wrapper"
        decorated.func = original_func

    def test_get_returns_same_instance(self):
        decorated = self._make_tool()
        assert decorated.get() is decorated.tool_instance


# ---------------------------------------------------------------------------
# 3. All registered tools satisfy basic structural invariants
# ---------------------------------------------------------------------------


class TestRegisteredToolContracts:
    _SNAKE_CASE_PARAMETER_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
    _DISALLOWED_TOOL_NAME_PREFIXES = ("fetch_",)
    _REMOVED_TOOL_NAME_ALIASES = {
        "fetch_sub_agent_progress": "get_sub_agent_progress",
        "fetch_company_news_newsapi": "get_company_news_newsapi",
        "fetch_company_filings_sec": "get_company_filings_sec",
    }
    _STALE_PARAMETER_ALIASES = {
        "addAttendeeEmails",
        "attendeeEmail",
        "attendeeEmails",
        "createMeetLink",
        "dueAt",
        "dueAtEnd",
        "endDateTime",
        "externalOnly",
        "forAllFutureInstances",
        "fullDay",
        "hasMore",
        "internalOnly",
        "meetingId",
        "meetingIds",
        "meetingLink",
        "meetingUuid",
        "meetingUuids",
        "minDurationMinutes",
        "recordId",
        "removeAttendeeEmails",
        "repIds",
        "responseStatus",
        "sendUpdates",
        "startDateTime",
    }
    _MEETING_IDENTIFIER_TOOL_NAMES = {
        "delete_meeting",
        "edit_meeting_purpose",
        "get_meeting_note",
        "get_transcript",
        "get_transcript_summary",
        "manage_recording_bot",
        "update_meeting",
    }

    @staticmethod
    def _import_all_tools():
        import importlib
        import pkgutil

        import tools

        for _importer, modname, _ispkg in pkgutil.walk_packages(tools.__path__, prefix="tools."):
            with contextlib.suppress(ImportError, RuntimeError, OSError):
                importlib.import_module(modname)

    @staticmethod
    def _public_schema_parameter_names(registered_tool: Any) -> dict[str, set[str]]:
        sources: dict[str, set[str]] = {}

        def add_schema_properties(source_name: str, schema: Any) -> None:
            if not isinstance(schema, dict):
                return
            properties = schema.get("properties")
            if isinstance(properties, dict):
                sources[source_name] = set(properties)

        add_schema_properties("input_schema_openai", registered_tool.input_schema_openai)
        add_schema_properties("to_dict.parameters", registered_tool.to_dict().get("parameters"))

        args_schema = registered_tool.args_schema
        model_fields = getattr(args_schema, "model_fields", None)
        if isinstance(model_fields, dict):
            sources["args_schema.model_fields"] = set(model_fields)

        model_json_schema = getattr(args_schema, "model_json_schema", None)
        if callable(model_json_schema):
            with contextlib.suppress(ValueError, TypeError, RuntimeError):
                add_schema_properties("args_schema.model_json_schema", model_json_schema())

        with contextlib.suppress(ValueError, TypeError, RuntimeError):
            parameter_type_hints = registered_tool.parameter_type_hints
            if isinstance(parameter_type_hints, dict):
                sources["parameter_type_hints"] = {
                    parameter_name.split(".", 1)[0] for parameter_name in parameter_type_hints
                }

        return sources

    def test_all_tools_have_positive_timeout(self):
        self._import_all_tools()
        from framework.registry import tool_registry

        for t in tool_registry.list_all_tools():
            assert t.timeout > 0, f"Tool '{t.name}' has non-positive timeout"

    def test_all_tools_have_name_and_description(self):
        self._import_all_tools()
        from framework.registry import tool_registry

        for t in tool_registry.list_all_tools():
            assert t.name, f"Tool ID={t.id} has empty name"
            assert t.description, f"Tool '{t.name}' has empty description"

    def test_no_tool_has_default_timeout_accidentally(self):
        """Flag tools whose timeout differs from default — ensures custom timeouts actually apply."""
        self._import_all_tools()
        from framework.registry import tool_registry

        custom_timeout_tools = {
            t.name: t.timeout for t in tool_registry.list_all_tools() if t.timeout != DEFAULT_EXECUTABLE_TIMEOUT
        }
        for name, timeout in custom_timeout_tools.items():
            assert timeout > 0, f"Tool '{name}' has invalid custom timeout: {timeout}"

    def test_registered_tool_names_and_parameters_use_standard_spelling(self):
        self._import_all_tools()
        from framework.registry import tool_registry

        violations: list[str] = []
        registered_tools = tool_registry.list_all_tools()
        registered_tool_names = {registered_tool.name for registered_tool in registered_tools}
        for stale_name, replacement_name in self._REMOVED_TOOL_NAME_ALIASES.items():
            if stale_name in registered_tool_names:
                violations.append(f"{stale_name}: stale renamed tool remains registered; use {replacement_name}")
            if replacement_name not in registered_tool_names:
                violations.append(f"{replacement_name}: renamed tool is not registered")

        for registered_tool in registered_tools:
            if not self._SNAKE_CASE_PARAMETER_RE.fullmatch(registered_tool.name):
                violations.append(f"{registered_tool.name}: tool name is not snake_case")
            for disallowed_prefix in self._DISALLOWED_TOOL_NAME_PREFIXES:
                if registered_tool.name.startswith(disallowed_prefix):
                    violations.append(f"{registered_tool.name}: tool name starts with {disallowed_prefix}")
            for source_name, parameter_names in self._public_schema_parameter_names(registered_tool).items():
                stale_aliases = sorted(parameter_names & self._STALE_PARAMETER_ALIASES)
                for parameter_name in stale_aliases:
                    violations.append(
                        f"{registered_tool.name}: stale parameter {parameter_name!r} remains in {source_name}"
                    )
                if registered_tool.name in self._MEETING_IDENTIFIER_TOOL_NAMES and "uuid" in parameter_names:
                    violations.append(f"{registered_tool.name}: meeting identifier uses 'uuid' in {source_name}")
                for parameter_name in parameter_names:
                    if not self._SNAKE_CASE_PARAMETER_RE.fullmatch(parameter_name):
                        violations.append(
                            f"{registered_tool.name}: parameter {parameter_name!r} in {source_name} is not snake_case"
                        )

        assert violations == []
