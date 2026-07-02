"""
Secure Executor for Tool Code Execution

RestrictedPython-only secure execution for legacy Python function_code tools.
Customer JavaScript/TypeScript tools use the Deno sandbox instead.
"""

import ast
import builtins
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import math
import os
import statistics
import sys
import time
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.tools.sandbox.probe import (
    SandboxProbeResult,
    customer_sandbox_required,
    customer_toolkits_enabled,
    customer_toolkits_require_wasm,
    probe_sandbox_runner,
    probe_wasm_sandbox,
)

try:
    from RestrictedPython import compile_restricted
    from RestrictedPython.Eval import default_guarded_getitem
    from RestrictedPython.Guards import (
        guarded_iter_unpack_sequence,
        guarded_unpack_sequence,
        safe_builtins,
        safer_getattr,
    )
    from RestrictedPython.PrintCollector import PrintCollector
except ImportError:  # pragma: no cover
    compile_restricted = None  # type: ignore[assignment]
    default_guarded_getitem = None  # type: ignore[assignment]
    guarded_iter_unpack_sequence = None  # type: ignore[assignment]
    guarded_unpack_sequence = None  # type: ignore[assignment]
    safe_builtins = None  # type: ignore[assignment]
    safer_getattr = None  # type: ignore[assignment]
    PrintCollector = None  # type: ignore[assignment]

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    import pandas as pd  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    pd = None  # type: ignore[assignment]

logger = get_logger()

_ALLOWED_IMPORTS: dict[str, Any] = {
    "json": json,
    "math": math,
    "statistics": statistics,
    "datetime": sys.modules["datetime"],
}
_TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}
_RESTRICTED_PYTHON_DEV_ENVIRONMENTS = {"dev", "development", "test", "testing", "local"}


def _env_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def _restricted_python_fallback_allowed() -> bool:
    if _env_truthy("AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK"):
        return True
    environment = os.getenv("ENVIRONMENT")
    return bool(environment and environment.strip().lower() in _RESTRICTED_PYTHON_DEV_ENVIRONMENTS)


def _restricted_import(name: str, _globals=None, _locals=None, _fromlist=(), level: int = 0):
    root_name = name.split(".", 1)[0]
    if level != 0 or root_name not in _ALLOWED_IMPORTS:
        raise ImportError(f"Import of '{name}' is not allowed in secure tool execution")
    return _ALLOWED_IMPORTS[root_name]


@dataclass
class SecureExecutionResult:
    success: bool
    result: Any = None
    output: str = ""
    error: str | None = None
    execution_time: float = 0.0


class SecureExecutor:
    """RestrictedPython secure executor for legacy Python function_code tools."""

    def __init__(self, timeout: float = 10.0, *, mode: str = "auto"):
        self.timeout = timeout
        if mode in {"wasm", "deno"}:
            raise RuntimeError(f"SecureExecutor does not support sandbox_mode={mode!r}")
        if mode == "restricted" and not _restricted_python_fallback_allowed():
            raise RuntimeError(
                "RestrictedPython tool execution is disabled outside development/test. "
                "Use sandbox_mode='deno' for customer tools."
            )
        self.mode = mode

    def execute_securely(self, code: str, function_name: str, args: tuple, kwargs: dict) -> SecureExecutionResult:
        if not self._has_restricted_python():
            return SecureExecutionResult(success=False, error="RestrictedPython is not installed")
        if not _restricted_python_fallback_allowed():
            return SecureExecutionResult(
                success=False,
                error=(
                    "RestrictedPython tool execution is disabled outside development/test. "
                    "Use sandbox_mode='deno' for customer tools."
                ),
            )

        start_time = time.monotonic()
        if self._code_defines_async_function(code):
            return SecureExecutionResult(
                success=False,
                error="Async Python function_code is not supported; use sandbox_mode='deno' for async tools",
                execution_time=time.monotonic() - start_time,
            )
        execution_code = self._prepare_execution_code(
            code,
            function_name,
            args,
            kwargs,
            support_awaitable=False,
            emit_result_print=False,
        )
        return self._execute_with_restricted_python(execution_code, start_time)

    def _has_restricted_python(self) -> bool:
        return compile_restricted is not None

    @staticmethod
    def _code_defines_async_function(code: str) -> bool:
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        return any(isinstance(node, ast.AsyncFunctionDef) for node in tree.body)

    def _prepare_execution_code(
        self,
        code: str,
        function_name: str,
        args: tuple,
        kwargs: dict,
        *,
        support_awaitable: bool,  # noqa: ARG002
        emit_result_print: bool,
    ) -> str:
        try:
            args_json = json.dumps(list(args))
            kwargs_json = json.dumps(kwargs)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Function arguments must be JSON-serializable: {e}") from e

        execution_code = code + "\n\n"
        execution_code += "import json\n"
        execution_code += f"args = json.loads({args_json!r})\n"
        execution_code += f"kwargs = json.loads({kwargs_json!r})\n"
        execution_code += f"result = {function_name}(*args, **kwargs)\n"
        if emit_result_print:
            execution_code += "print(json.dumps(result, default=str) if result is not None else 'null')\n"
        return execution_code

    def _execute_with_restricted_python(self, code: str, start_time: float) -> SecureExecutionResult:
        if compile_restricted is None:
            return SecureExecutionResult(success=False, error="RestrictedPython is not installed")

        assert safe_builtins is not None
        assert PrintCollector is not None
        assert safer_getattr is not None
        assert default_guarded_getitem is not None
        assert guarded_unpack_sequence is not None
        assert guarded_iter_unpack_sequence is not None

        compiled_code = compile_restricted(code, "<string>", "exec")
        if compiled_code is None:
            return SecureExecutionResult(
                success=False,
                error="Code contains restricted operations",
                execution_time=time.monotonic() - start_time,
            )

        restricted_globals = self._build_restricted_globals()
        try:
            exec(compiled_code, restricted_globals)  # noqa: S102
            print_collectors = restricted_globals.pop("_print_collectors")
            try:
                printed = restricted_globals.get("printed")
                collector_output = (
                    printed
                    if isinstance(printed, str)
                    else "".join(str(collector()) for collector in print_collectors if callable(collector))
                )
            except (ValueError, TypeError, RuntimeError):
                collector_output = ""
            output = collector_output
            result = restricted_globals.get("result")
            if result is None and "execute_analysis" in restricted_globals:
                with contextlib.suppress(Exception):
                    result = restricted_globals["execute_analysis"]()

            try:
                json_tail = json.dumps(result, default=str) if result is not None else "null"
                output = (output + ("\n" if output and not output.endswith("\n") else "")) + json_tail
            except (json.JSONDecodeError, KeyError, TypeError):
                pass

            return SecureExecutionResult(
                success=True,
                result=result,
                output=output,
                execution_time=time.monotonic() - start_time,
            )
        except Exception as exc:  # noqa: BLE001
            return SecureExecutionResult(
                success=False,
                error=str(exc),
                execution_time=time.monotonic() - start_time,
            )

    def _build_restricted_globals(self) -> dict[str, Any]:
        assert safe_builtins is not None
        assert PrintCollector is not None
        assert safer_getattr is not None
        assert default_guarded_getitem is not None
        assert guarded_unpack_sequence is not None
        assert guarded_iter_unpack_sequence is not None

        safe_builtins_with_import = safe_builtins.copy()
        safe_builtins_with_import["__import__"] = _restricted_import
        for name in (
            "hasattr",
            "len",
            "range",
            "list",
            "dict",
            "tuple",
            "set",
            "int",
            "float",
            "str",
            "bool",
            "max",
            "min",
            "sum",
            "abs",
            "round",
            "sorted",
            "zip",
            "enumerate",
            "any",
            "all",
            "map",
            "filter",
            "isinstance",
        ):
            safe_builtins_with_import[name] = getattr(builtins, name)
        safe_builtins_with_import["_apply_"] = lambda f, *args, **kwargs: f(*args, **kwargs)

        print_collectors: list[Any] = []
        print_collector_cls = PrintCollector

        def _make_print_collector(_getattr_=None):
            collector = print_collector_cls(_getattr_)
            print_collectors.append(collector)
            return collector

        restricted_globals = {
            "__builtins__": safe_builtins_with_import,
            "__name__": "__main__",
            "_print_": _make_print_collector,
            "_getattr_": safer_getattr,
            "_getitem_": default_guarded_getitem,
            "_getiter_": iter,
            "_unpack_sequence_": guarded_unpack_sequence,
            "_iter_unpack_sequence_": guarded_iter_unpack_sequence,
            "_write_": lambda x: x,
            "json": json,
            "math": math,
            "statistics": statistics,
            "datetime": datetime,
            "timedelta": timedelta,
            "_print_collectors": print_collectors,
        }
        if np is not None:
            restricted_globals["numpy"] = np
            restricted_globals["np"] = np
        if pd is not None:
            restricted_globals["pandas"] = pd
            restricted_globals["pd"] = pd
        return restricted_globals


__all__ = [
    "SandboxProbeResult",
    "SecureExecutionResult",
    "SecureExecutor",
    "customer_sandbox_required",
    "customer_toolkits_enabled",
    "customer_toolkits_require_wasm",
    "probe_sandbox_runner",
    "probe_wasm_sandbox",
]
