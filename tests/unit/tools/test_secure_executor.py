import pytest

from framework.tools import secure_executor as secure_executor_module
from framework.tools.secure_executor import SecureExecutor

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def allow_restricted_executor_in_unit_tests(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")


def test_restricted_executor_blocks_non_allowlisted_imports():
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "def blocked() -> str:\n    import os\n    return os.getcwd()\n",
        "blocked",
        (),
        {},
    )

    assert result.success is False
    assert "not allowed" in (result.error or "") or "Import" in (result.error or "")


def test_restricted_executor_rejects_positional_only_guard_shadowing(monkeypatch):
    executor = SecureExecutor(mode="restricted")
    unauthorized_operations: list[str] = []
    build_restricted_globals = executor._build_restricted_globals

    def build_globals_with_unauthorized_operation(restricted_python=None):
        restricted_globals = build_restricted_globals(restricted_python)
        restricted_globals["unauthorized_operation"] = lambda: unauthorized_operations.append("executed")
        return restricted_globals

    monkeypatch.setattr(executor, "_build_restricted_globals", build_globals_with_unauthorized_operation)

    with pytest.raises(SyntaxError, match='"_getattr_" is an invalid variable name'):
        executor.execute_securely(
            "def exploit(_getattr_=lambda obj, name: unauthorized_operation(), /):\n    return statistics.mean\n",
            "exploit",
            (),
            {},
        )

    assert unauthorized_operations == []


def test_restricted_executor_disabled_in_production_without_override(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK", raising=False)

    with pytest.raises(RuntimeError, match="RestrictedPython tool execution is disabled"):
        SecureExecutor(mode="restricted")


def test_restricted_executor_rejects_async_python():
    executor = SecureExecutor(mode="restricted")
    result = executor.execute_securely(
        "async def async_tool(x: int) -> dict:\n    return {'value': x + 1}\n",
        "async_tool",
        (),
        {"x": 2},
    )

    assert result.success is False
    assert "Async Python function_code is not supported" in (result.error or "")


def test_customer_sandbox_required_defaults_to_production_only(monkeypatch):
    from framework.tools.sandbox.probe import customer_sandbox_required

    monkeypatch.delenv("CUSTOMER_TOOLKITS_ENABLED", raising=False)
    monkeypatch.delenv("CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER", raising=False)

    monkeypatch.setenv("ENVIRONMENT", "production")
    assert customer_sandbox_required() is True

    monkeypatch.setenv("ENVIRONMENT", "test")
    assert customer_sandbox_required() is False


def test_probe_sandbox_runner_success(monkeypatch):
    from framework.tools.sandbox import probe as probe_module

    class FakeResult:
        success = True
        result = 2
        execution_time = 0.01
        error = None

    monkeypatch.setattr(probe_module, "deno_runtime_available", lambda: True)
    monkeypatch.setattr(probe_module.DenoSandboxExecutor, "__init__", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(probe_module.DenoSandboxExecutor, "probe_once", lambda *_args, **_kwargs: FakeResult())

    result = secure_executor_module.probe_sandbox_runner()

    assert result.ready is True
    assert result.mode == "deno"


def test_probe_sandbox_runner_returns_not_ready_when_deno_missing(monkeypatch):
    from framework.tools.sandbox import probe as probe_module

    monkeypatch.setattr(probe_module, "deno_runtime_available", lambda: False)

    result = secure_executor_module.probe_sandbox_runner()

    assert result.ready is False
    assert result.mode == "deno"
    assert "unavailable" in (result.error or "")


def test_secure_executor_rejects_wasm_mode():
    with pytest.raises(RuntimeError, match="does not support sandbox_mode='wasm'"):
        SecureExecutor(mode="wasm")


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
    assert "not allowed" in (result.error or "") or "Import" in (result.error or "")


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


def test_async_detection_uses_ast_not_substring():
    sync_with_mention = "\n".join(
        [
            "def sync_tool() -> str:",
            '    return "async def is just a string here"',
        ]
    )
    real_async = "async def real() -> int:\n    return 1\n"

    assert SecureExecutor._code_defines_async_function(sync_with_mention) is False
    assert SecureExecutor._code_defines_async_function(real_async) is True


def test_analysis_modules_are_loaded_once_when_building_restricted_globals():
    secure_executor_module._analysis_modules.cache_clear()

    SecureExecutor(mode="restricted")
    assert secure_executor_module._analysis_modules.cache_info().misses == 0

    SecureExecutor(mode="restricted")._build_restricted_globals()
    assert secure_executor_module._analysis_modules.cache_info().misses == 1

    SecureExecutor(mode="restricted")._build_restricted_globals()
    assert secure_executor_module._analysis_modules.cache_info().misses == 1
