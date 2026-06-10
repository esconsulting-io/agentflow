"""
Secure Executor for Tool Code Execution

This module provides sandboxed code execution for user-defined tools using
WASM (preferred) or RestrictedPython (fallback).
"""

import ast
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

# Optional dependencies used by secure execution modes.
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

try:
    from wasm_exec import WasmExecutor
except ImportError:  # pragma: no cover
    WasmExecutor = None  # type: ignore[assignment]

# `asyncio` is intentionally excluded — exposing it would let user tool code
# call `asyncio.create_subprocess_exec` / `asyncio.create_subprocess_shell`
# and bypass the sandbox to spawn arbitrary OS processes. RestrictedPython's
# `safer_getattr` doesn't block these names because they don't start with `_`.
# Async user-tool dispatch lives in `framework.tools.tool` (which uses the
# real running loop), not here.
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
    """Result of secure code execution."""

    success: bool
    result: Any = None
    output: str = ""
    error: str | None = None
    execution_time: float = 0.0


@dataclass(frozen=True)
class SandboxProbeResult:
    """Result of checking the customer-toolkit sandbox runtime."""

    ready: bool
    mode: str
    execution_time: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, bool | float | str]:
        payload: dict[str, bool | float | str] = {
            "ready": self.ready,
            "mode": self.mode,
            "execution_time": self.execution_time,
        }
        if self.error:
            payload["error"] = self.error
        return payload


def customer_toolkits_enabled() -> bool:
    """Return whether tenant-imported customer toolkits should be available."""
    raw = os.getenv("CUSTOMER_TOOLKITS_ENABLED")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def customer_toolkits_require_wasm() -> bool:
    """Return whether startup/readiness must fail when the WASM sandbox is unavailable."""
    if not customer_toolkits_enabled():
        return False
    raw = os.getenv("CUSTOMER_TOOLKITS_REQUIRE_WASM")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY_ENV_VALUES
    environment = os.getenv("ENVIRONMENT", "").strip().lower()
    return bool(environment and environment not in _RESTRICTED_PYTHON_DEV_ENVIRONMENTS)


def probe_wasm_sandbox() -> SandboxProbeResult:
    """Instantiate and execute a tiny WASM sandbox program."""
    try:
        executor = SecureExecutor(mode="wasm")
        if not executor._use_wasm:
            return SandboxProbeResult(ready=False, mode="wasm", error="WASM sandbox probe did not use WASM")
        result = executor.execute_securely(
            "def __agentflow_wasm_probe(value: int) -> dict:\n    return {'value': value + 1}\n",
            "__agentflow_wasm_probe",
            (),
            {"value": 1},
        )
    except Exception as exc:  # noqa: BLE001 - probe returns a readiness payload instead of raising
        return SandboxProbeResult(ready=False, mode="wasm", error=str(exc))

    if not result.success:
        return SandboxProbeResult(
            ready=False,
            mode="wasm",
            execution_time=result.execution_time,
            error=result.error or "WASM sandbox probe failed",
        )
    if result.result != {"value": 2}:
        return SandboxProbeResult(
            ready=False,
            mode="wasm",
            execution_time=result.execution_time,
            error=f"WASM sandbox probe returned unexpected result: {result.result!r}",
        )
    return SandboxProbeResult(ready=True, mode="wasm", execution_time=result.execution_time)


class SecureExecutor:
    """Lightweight secure executor using WASM or RestrictedPython."""

    def __init__(self, timeout: float = 10.0, *, mode: str = "auto"):
        self.timeout = timeout
        self.mode = mode
        self._use_wasm = False
        self._executor = None
        self._initialize()

    def _initialize(self) -> None:
        """Initialize WASM executor with RestrictedPython fallback."""
        if self.mode == "restricted":
            if not _restricted_python_fallback_allowed():
                raise RuntimeError(
                    "RestrictedPython tool execution is disabled outside development/test. "
                    "Use the WASM sandbox or set AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK=true."
                )
            # Force RestrictedPython path (when available).
            self._use_wasm = False
            self._executor = None
            return

        # Respect environment flag to disable WASM
        if _env_truthy("AGENTFLOW_DISABLE_WASM"):
            if self.mode == "wasm":
                raise RuntimeError("WASM execution mode requested but AGENTFLOW_DISABLE_WASM is set")
            if not _restricted_python_fallback_allowed():
                raise RuntimeError(
                    "AGENTFLOW_DISABLE_WASM would require RestrictedPython fallback, which is disabled outside "
                    "development/test. Set AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK=true to override."
                )
            logger.debug("WASM executor disabled via AGENTFLOW_DISABLE_WASM; using RestrictedPython")
            return
        # Try WASM first
        try:
            if WasmExecutor is None:
                raise ImportError("wasm_exec is not installed")
            self._executor = WasmExecutor()
            self._use_wasm = True
            logger.info("WASM executor initialized successfully")
            return
        except ImportError:
            logger.debug("WASM executor not available, using RestrictedPython")
        except (ValueError, TypeError, RuntimeError) as e:
            logger.debug(f"WASM executor failed: {e}, using RestrictedPython")
        finally:
            if self.mode == "wasm" and not self._use_wasm:
                raise RuntimeError("WASM execution mode requested but WASM executor is unavailable")
        if not self._use_wasm and not _restricted_python_fallback_allowed():
            raise RuntimeError(
                "WASM executor is unavailable and RestrictedPython fallback is disabled outside development/test. "
                "Install/enable WASM or set AGENTFLOW_ALLOW_RESTRICTEDPYTHON_TOOL_FALLBACK=true."
            )

    def execute_securely(self, code: str, function_name: str, args: tuple, kwargs: dict) -> SecureExecutionResult:
        """Execute function call securely in sandbox."""
        if not self._use_wasm and not self._has_restricted_python():
            raise RuntimeError(
                "No secure execution environment available. "
                "WASM is disabled and RestrictedPython is not installed. "
                "Cannot execute code without sandboxing for security reasons."
            )

        start_time = time.monotonic()

        try:
            has_async_def = self._code_defines_async_function(code)
            if self._use_wasm and self._executor:
                # Execute in WASM sandbox
                try:
                    execution_code = self._prepare_execution_code(
                        code,
                        function_name,
                        args,
                        kwargs,
                        support_awaitable=True,
                        emit_result_print=True,
                    )
                    result = self._executor.exec(execution_code)
                    output = self._result_text(result)
                    execution_time = time.monotonic() - start_time

                    return SecureExecutionResult(
                        success=True,
                        result=self._parse_result_text(output),
                        output=output,
                        execution_time=execution_time,
                    )
                except Exception as e:  # noqa: BLE001 - WASM fallback should preserve tool availability
                    if (
                        self.mode == "wasm"
                        or has_async_def
                        or not self._has_restricted_python()
                        or not _restricted_python_fallback_allowed()
                    ):
                        raise
                    logger.debug(f"WASM execution failed, falling back to RestrictedPython: {e}")

            # Execute with RestrictedPython
            if has_async_def:
                return SecureExecutionResult(
                    success=False,
                    error="Async function_code requires the WASM sandbox",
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

        except (ImportError, ValueError, TypeError, RuntimeError) as e:
            execution_time = time.monotonic() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"Secure execution failed: {str(e)}",
                execution_time=execution_time,
            )

    def _has_restricted_python(self) -> bool:
        """Check if RestrictedPython is available."""
        return compile_restricted is not None

    @staticmethod
    def _code_defines_async_function(code: str) -> bool:
        """Return True when any top-level definition in ``code`` is async.

        Substring matches like ``"async def " in code`` produce false positives
        for sync functions whose docstrings, comments, or string literals
        mention ``async def``. We parse the module and look for top-level
        ``ast.AsyncFunctionDef`` nodes — covering both the target function and
        any async helpers it might await. Nested async closures are ignored
        because they cannot be the entrypoint, and the sync target can run
        under RestrictedPython regardless of unreachable inner definitions.

        A SyntaxError means there's no usable definition either way; returning
        False routes to the existing path so the underlying syntax error
        surfaces from the actual sandbox rather than being masked here.
        """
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
        support_awaitable: bool,
        emit_result_print: bool,
    ) -> str:
        """Prepare code for secure execution."""
        # Convert arguments to JSON-serializable format
        try:
            args_json = json.dumps(list(args))
            kwargs_json = json.dumps(kwargs)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Function arguments must be JSON-serializable: {e}") from e

        # Splice args via repr() rather than naive quote-escaping. repr(str)
        # produces a valid Python string literal for any input, including
        # backslashes, embedded quotes, and unicode — the prior
        # .replace("'", "\\'") path was bypassable with crafted escape
        # sequences and could allow sandbox escape by injecting code into
        # the generated execution string.
        execution_code = code + "\n\n"
        execution_code += "# Execute function securely\n"
        execution_code += "import json\n"
        if support_awaitable:
            execution_code += "def resolve_awaitable(value):\n"
            execution_code += "    if not hasattr(value, '__await__'):\n"
            execution_code += "        return value\n"
            execution_code += "    iterator = value.__await__()\n"
            execution_code += "    try:\n"
            execution_code += "        next(iterator)\n"
            execution_code += "    except StopIteration as stop:\n"
            execution_code += "        return stop.value\n"
            execution_code += "    raise RuntimeError('Secure async tools cannot await external operations')\n"
        execution_code += f"args = json.loads({args_json!r})\n"
        execution_code += f"kwargs = json.loads({kwargs_json!r})\n"
        execution_code += f"result = {function_name}(*args, **kwargs)\n"
        if support_awaitable:
            execution_code += "result = resolve_awaitable(result)\n"
        if emit_result_print:
            execution_code += "print(json.dumps(result, default=str) if result is not None else 'null')\n"

        return execution_code

    def _result_text(self, result: Any) -> str:
        """Return stdout text from a WASM result object or plain value."""
        if hasattr(result, "text"):
            return str(result.text)
        if hasattr(result, "output"):
            return str(result.output)
        return str(result)

    def _parse_result_text(self, result_str: str) -> Any:
        """Parse execution result text."""
        text = result_str.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            last_line = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")
            if last_line and last_line != text:
                with contextlib.suppress(json.JSONDecodeError):
                    return json.loads(last_line)
            return text

    def _execute_with_restricted_python(self, code: str, start_time: float) -> SecureExecutionResult:
        """Execute code using RestrictedPython."""
        if compile_restricted is None:
            return SecureExecutionResult(
                success=False,
                error="RestrictedPython is not installed",
                execution_time=time.monotonic() - start_time,
            )
        assert safe_builtins is not None
        assert PrintCollector is not None
        assert safer_getattr is not None
        assert default_guarded_getitem is not None
        assert guarded_unpack_sequence is not None
        assert guarded_iter_unpack_sequence is not None

        # Compile with restrictions
        compiled_code = compile_restricted(code, "<string>", "exec")
        if compiled_code is None:
            return SecureExecutionResult(
                success=False,
                error="Code contains restricted operations",
                execution_time=time.monotonic() - start_time,
            )

        # Create safe builtins with allowlisted imports.
        safe_builtins_with_import = safe_builtins.copy()
        safe_builtins_with_import["__import__"] = _restricted_import
        safe_builtins_with_import["hasattr"] = hasattr
        # Common safe builtins used in analysis code
        safe_builtins_with_import["len"] = len
        safe_builtins_with_import["range"] = range
        safe_builtins_with_import["list"] = list
        safe_builtins_with_import["dict"] = dict
        safe_builtins_with_import["tuple"] = tuple
        safe_builtins_with_import["set"] = set
        safe_builtins_with_import["int"] = int
        safe_builtins_with_import["float"] = float
        safe_builtins_with_import["str"] = str
        safe_builtins_with_import["bool"] = bool
        safe_builtins_with_import["max"] = max
        safe_builtins_with_import["min"] = min
        safe_builtins_with_import["sum"] = sum
        safe_builtins_with_import["abs"] = abs
        safe_builtins_with_import["round"] = round
        safe_builtins_with_import["sorted"] = sorted
        safe_builtins_with_import["zip"] = zip
        safe_builtins_with_import["enumerate"] = enumerate
        safe_builtins_with_import["any"] = any
        safe_builtins_with_import["all"] = all
        safe_builtins_with_import["map"] = map
        safe_builtins_with_import["filter"] = filter
        safe_builtins_with_import["isinstance"] = isinstance
        safe_builtins_with_import["_apply_"] = lambda f, *args, **kwargs: f(*args, **kwargs)

        print_collectors = []
        print_collector_cls = PrintCollector

        def _make_print_collector(_getattr_=None):
            collector = print_collector_cls(_getattr_)
            print_collectors.append(collector)
            return collector

        restricted_globals = {
            "__builtins__": safe_builtins_with_import,
            "__name__": "__main__",
            "_print_": _make_print_collector,
            # Essential guards
            "_getattr_": safer_getattr,
            "_getitem_": default_guarded_getitem,
            "_getiter_": iter,
            "_unpack_sequence_": guarded_unpack_sequence,
            "_iter_unpack_sequence_": guarded_iter_unpack_sequence,
            "_write_": lambda x: x,
            # Pre-imported safe modules. Tools that only need stdlib (json,
            # math, statistics, datetime) run without numpy/pandas installed;
            # see the conditional injects below.
            "json": json,
            "math": math,
            "statistics": statistics,
            "datetime": datetime,
            "timedelta": timedelta,
            # `asyncio` deliberately not surfaced — see the comment on
            # `_ALLOWED_IMPORTS` above for the subprocess-escape rationale.
        }
        # numpy/pandas are convenience injects for analysis-style tool code.
        # We only bind the names when the modules are actually importable —
        # otherwise the tool would see `pd = None` and confusingly hit
        # `AttributeError: 'NoneType' has no attribute 'DataFrame'`.
        # Tools that don't reference these names work fine without them.
        if np is not None:
            restricted_globals["numpy"] = np
            restricted_globals["np"] = np
        if pd is not None:
            restricted_globals["pandas"] = pd
            restricted_globals["pd"] = pd

        try:
            exec(compiled_code, restricted_globals)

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
            execution_time = time.monotonic() - start_time

            # Try to get the result from the execution context
            result = restricted_globals.get("result")
            if result is None and "execute_analysis" in restricted_globals:
                with contextlib.suppress(Exception):
                    result = restricted_globals["execute_analysis"]()

            # Ensure output ends with a JSON of result so upstream can parse
            try:
                json_tail = json.dumps(result, default=str) if result is not None else "null"
                output = (output + ("\n" if output and not output.endswith("\n") else "")) + json_tail
            except (json.JSONDecodeError, KeyError, TypeError):
                pass

            return SecureExecutionResult(
                success=True,
                result=result,
                output=output,
                execution_time=execution_time,
            )

        except (json.JSONDecodeError, KeyError, TypeError) as e:
            execution_time = time.monotonic() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"RestrictedPython execution failed: {str(e)}",
                execution_time=execution_time,
            )
