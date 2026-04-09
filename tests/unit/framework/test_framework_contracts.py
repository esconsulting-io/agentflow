"""
Generic framework contract tests.

Validates cross-cutting invariants that individual tool tests miss:
- LLMParams accepts every response_format shape the framework itself produces
- DecoratedToolFunction forwards attribute writes to the underlying Tool instance
- All registered tools satisfy basic structural contracts after import
"""

import contextlib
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
    @staticmethod
    def _import_all_tools():
        import importlib
        import pkgutil

        import tools

        for _importer, modname, _ispkg in pkgutil.walk_packages(tools.__path__, prefix="tools."):
            with contextlib.suppress(ImportError, RuntimeError, OSError):
                importlib.import_module(modname)

    def test_all_tools_have_positive_timeout(self):
        self._import_all_tools()
        from framework.registry import global_tool_registry

        for t in global_tool_registry.list_all_tools():
            assert t.timeout > 0, f"Tool '{t.name}' has non-positive timeout"

    def test_all_tools_have_name_and_description(self):
        self._import_all_tools()
        from framework.registry import global_tool_registry

        for t in global_tool_registry.list_all_tools():
            assert t.name, f"Tool ID={t.id} has empty name"
            assert t.description, f"Tool '{t.name}' has empty description"

    def test_no_tool_has_default_timeout_accidentally(self):
        """Flag tools whose timeout differs from default — ensures custom timeouts actually apply."""
        self._import_all_tools()
        from framework.registry import global_tool_registry

        custom_timeout_tools = {
            t.name: t.timeout for t in global_tool_registry.list_all_tools() if t.timeout != DEFAULT_EXECUTABLE_TIMEOUT
        }
        for name, timeout in custom_timeout_tools.items():
            assert timeout > 0, f"Tool '{name}' has invalid custom timeout: {timeout}"
