import io

import pytest

from framework.tools import secure_executor as secure_executor_module
from framework.tools.secure_executor import SecureExecutor
from framework.tools.tool import Tool

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def allow_restricted_executor_in_unit_tests(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")


@pytest.mark.asyncio
async def test_secure_function_code_supports_async_def():
    tool = Tool(
        name="async_secure_tool",
        description="async secure",
        function_code="async def async_secure_tool(x: int) -> dict:\n    return {'value': x + 1}\n",
        secure_execution=True,
        args_schema={
            "type": "object",
            "properties": {"x": {"type": "integer"}},
            "required": ["x"],
        },
    )

    result = await tool._execute_securely({"x": 2}, None)  # type: ignore[arg-type]

    assert result == {"value": 3}


def test_restricted_executor_blocks_non_allowlisted_imports():
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "def blocked() -> str:\n    import os\n    return os.getcwd()\n",
        "blocked",
        (),
        {},
    )

    assert result.success is False
    assert "not allowed" in (result.error or "")


def test_restricted_executor_disabled_in_production_without_override(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK", raising=False)

    with pytest.raises(RuntimeError, match="RestrictedPython tool execution is disabled"):
        SecureExecutor(mode="restricted")


def test_restricted_executor_disabled_when_environment_unset_without_override(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK", raising=False)

    with pytest.raises(RuntimeError, match="RestrictedPython tool execution is disabled"):
        SecureExecutor(mode="restricted")


def test_auto_executor_refuses_production_restricted_fallback_when_wasm_unavailable(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK", raising=False)
    monkeypatch.setattr(secure_executor_module, "WasmExecutor", None)

    with pytest.raises(RuntimeError, match="RestrictedPython fallback is disabled"):
        SecureExecutor(mode="auto")


def test_auto_executor_refuses_unset_environment_restricted_fallback_when_wasm_unavailable(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK", raising=False)
    monkeypatch.setattr(secure_executor_module, "WasmExecutor", None)

    with pytest.raises(RuntimeError, match="RestrictedPython fallback is disabled"):
        SecureExecutor(mode="auto")


def test_customer_toolkits_require_wasm_defaults_to_production_only(monkeypatch):
    monkeypatch.delenv("CUSTOMER_TOOLKITS_ENABLED", raising=False)
    monkeypatch.delenv("CUSTOMER_TOOLKITS_REQUIRE_WASM", raising=False)

    monkeypatch.setenv("ENVIRONMENT", "production")
    assert secure_executor_module.customer_toolkits_require_wasm() is True

    monkeypatch.setenv("ENVIRONMENT", "test")
    assert secure_executor_module.customer_toolkits_require_wasm() is False


def test_customer_toolkits_require_wasm_respects_explicit_disable(monkeypatch):
    monkeypatch.setenv("CUSTOMER_TOOLKITS_ENABLED", "false")
    monkeypatch.setenv("CUSTOMER_TOOLKITS_REQUIRE_WASM", "true")
    monkeypatch.setenv("ENVIRONMENT", "production")

    assert secure_executor_module.customer_toolkits_require_wasm() is False


def test_probe_wasm_sandbox_success(monkeypatch):
    class FakeWasmResult:
        text = '{"value": 2}'

    class FakeWasmExecutor:
        def exec(self, _code):
            return FakeWasmResult()

    monkeypatch.setattr(secure_executor_module, "WasmExecutor", FakeWasmExecutor)

    result = secure_executor_module.probe_wasm_sandbox()

    assert result.ready is True
    assert result.mode == "wasm"
    assert result.to_dict()["ready"] is True


def test_probe_wasm_sandbox_returns_not_ready_on_runtime_error(monkeypatch):
    class FailingWasmExecutor:
        def exec(self, _code):
            raise RuntimeError("wasm unavailable")

    monkeypatch.setattr(secure_executor_module, "WasmExecutor", FailingWasmExecutor)

    result = secure_executor_module.probe_wasm_sandbox()

    assert result.ready is False
    assert result.mode == "wasm"
    assert "wasm unavailable" in (result.error or "")


def test_wasm_mode_refuses_disable_wasm_even_when_restricted_fallback_allowed(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_DISABLE_WASM", "true")
    monkeypatch.setenv("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK", "true")

    with pytest.raises(RuntimeError, match="AGENTFLOW_DISABLE_WASM"):
        SecureExecutor(mode="wasm")


def test_probe_wasm_sandbox_refuses_restricted_fallback(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_DISABLE_WASM", "true")
    monkeypatch.setenv("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK", "true")

    result = secure_executor_module.probe_wasm_sandbox()

    assert result.ready is False
    assert result.mode == "wasm"
    assert "AGENTFLOW_DISABLE_WASM" in (result.error or "")


def test_restricted_executor_blocks_inspect_frame_escape():
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "\n".join(
            [
                "def blocked() -> str:",
                "    import inspect",
                "    return str(inspect.currentframe() is not None)",
            ]
        ),
        "blocked",
        (),
        {},
    )

    assert result.success is False
    assert "not allowed" in (result.error or "")


def test_restricted_executor_blocks_asyncio_subprocess_escape():
    """`asyncio` exposes `create_subprocess_exec` / `create_subprocess_shell`
    which bypass the sandbox by spawning OS processes. RestrictedPython
    doesn't filter these via `safer_getattr` (no leading underscore), so
    the module must not appear in `_ALLOWED_IMPORTS` or
    `restricted_globals`."""
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "\n".join(
            [
                "def blocked() -> str:",
                "    import asyncio",
                "    return str(asyncio.create_subprocess_exec)",
            ]
        ),
        "blocked",
        (),
        {},
    )

    assert result.success is False
    assert "not allowed" in (result.error or "")


def test_restricted_executor_allows_json_and_math_imports():
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "\n".join(
            [
                "def allowed() -> dict:",
                "    import json",
                "    import math",
                "    return json.loads('{\"x\": 4}') | {'root': math.sqrt(9)}",
            ]
        ),
        "allowed",
        (),
        {},
    )

    assert result.success is True
    assert result.result == {"x": 4, "root": 3.0}


def test_restricted_executor_runs_sync_function_with_async_def_in_docstring():
    """A sync function whose docstring or string literal contains ``async def``
    must not be misclassified as an async tool. The naive substring check
    ``"async def " in code`` would flag this and reject it with a misleading
    "requires WASM sandbox" error."""
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "\n".join(
            [
                "def documented(x: int) -> dict:",
                '    """Example: ``async def doit(): ...`` is async-style.',
                "    Sync wrappers should still run on RestrictedPython.",
                '    """',
                "    note = 'mentions async def in a string'",
                "    return {'value': x + 1, 'note': note}",
            ]
        ),
        "documented",
        (5,),
        {},
    )

    assert result.success is True
    assert result.result == {"value": 6, "note": "mentions async def in a string"}


def test_async_detection_uses_ast_not_substring():
    """The AST-based detector must distinguish real async definitions from
    string-literal occurrences of ``async def``."""
    sync_with_mention = "\n".join(
        [
            "def sync_tool() -> str:",
            '    return "async def is just a string here"',
        ]
    )
    real_async = "async def real() -> int:\n    return 1\n"

    assert SecureExecutor._code_defines_async_function(sync_with_mention) is False
    assert SecureExecutor._code_defines_async_function(real_async) is True


def test_restricted_executor_emits_result_json_once_in_output():
    """The RestrictedPython path appends one canonical JSON tail of the
    result to ``output``. The generated code must NOT also ``print`` the
    result: that double-emits the result JSON into captured stdout, so
    ``output`` ends with the serialized result twice and corrupts any
    upstream consumer that parses the tail."""
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "\n".join(
            [
                "def make() -> dict:",
                "    return {'value': 7}",
            ]
        ),
        "make",
        (),
        {},
    )

    assert result.success is True
    assert result.result == {"value": 7}
    assert result.output.count('{"value": 7}') == 1


def test_restricted_executor_captures_prints_without_replacing_global_stdout(monkeypatch):
    sentinel_stdout = io.StringIO()
    monkeypatch.setattr(secure_executor_module.sys, "stdout", sentinel_stdout)
    executor = SecureExecutor(mode="restricted")

    result = executor.execute_securely(
        "\n".join(
            [
                "def make() -> dict:",
                "    print('sandbox log')",
                "    return {'value': 9}",
            ]
        ),
        "make",
        (),
        {},
    )

    assert secure_executor_module.sys.stdout is sentinel_stdout
    assert sentinel_stdout.getvalue() == ""
    assert result.success is True
    assert "sandbox log" in result.output
    assert result.output.endswith('{"value": 9}')


def test_wasm_executor_parses_final_result_line(monkeypatch):
    class FakeWasmResult:
        text = 'analysis log\n{"value": 7}'

    class FakeWasmExecutor:
        def exec(self, _code):
            return FakeWasmResult()

    monkeypatch.setattr(secure_executor_module, "WasmExecutor", FakeWasmExecutor)

    executor = SecureExecutor(mode="auto")
    result = executor.execute_securely(
        "def make() -> dict:\n    return {'value': 7}\n",
        "make",
        (),
        {},
    )

    assert result.success is True
    assert result.output == 'analysis log\n{"value": 7}'
    assert result.result == {"value": 7}


def test_prepare_execution_code_omits_result_print_when_not_requested():
    executor = SecureExecutor(mode="restricted")
    code = "def make() -> dict:\n    return {'value': 7}\n"

    with_print = executor._prepare_execution_code(code, "make", (), {}, support_awaitable=False, emit_result_print=True)
    without_print = executor._prepare_execution_code(
        code, "make", (), {}, support_awaitable=False, emit_result_print=False
    )

    assert "print(json.dumps(result" in with_print
    assert "print(json.dumps(result" not in without_print
