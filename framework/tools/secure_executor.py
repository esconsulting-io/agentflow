"""
Secure Executor for Tool Code Execution

This module provides sandboxed code execution for user-defined tools using
WASM (preferred) or RestrictedPython (fallback).
"""

import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
import io
import json
import math
import os
import statistics
import sys
import time
from typing import Any

from wasm_exec import WasmExecutor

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


@dataclass
class SecureExecutionResult:
    """Result of secure code execution."""

    success: bool
    result: Any = None
    output: str = ""
    error: str | None = None
    execution_time: float = 0.0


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
            # Force RestrictedPython path (when available).
            self._use_wasm = False
            self._executor = None
            return

        # Respect environment flag to disable WASM
        if str(os.getenv("AGENTFLOW_DISABLE_WASM", "false")).lower() in (
            "1",
            "true",
            "yes",
        ):
            logger.debug("WASM executor disabled via AGENTFLOW_DISABLE_WASM; using RestrictedPython")
            return
        # Try WASM first
        try:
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
            # Prepare secure execution code
            execution_code = self._prepare_execution_code(code, function_name, args, kwargs)

            if self._use_wasm and self._executor:
                # Execute in WASM sandbox
                result = self._executor.exec(execution_code)
                execution_time = time.monotonic() - start_time

                return SecureExecutionResult(
                    success=True,
                    result=self._parse_result(result),
                    output=str(result),
                    execution_time=execution_time,
                )
            else:
                # Execute with RestrictedPython
                return self._execute_with_restricted_python(execution_code, start_time)

        except (ValueError, TypeError, RuntimeError) as e:
            execution_time = time.monotonic() - start_time
            return SecureExecutionResult(
                success=False,
                error=f"Secure execution failed: {str(e)}",
                execution_time=execution_time,
            )

    def _has_restricted_python(self) -> bool:
        """Check if RestrictedPython is available."""
        return compile_restricted is not None

    def _prepare_execution_code(self, code: str, function_name: str, args: tuple, kwargs: dict) -> str:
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
        execution_code += f"args = json.loads({args_json!r})\n"
        execution_code += f"kwargs = json.loads({kwargs_json!r})\n"
        execution_code += f"result = {function_name}(*args, **kwargs)\n"
        execution_code += "print(json.dumps(result, default=str) if result is not None else 'null')\n"

        return execution_code

    def _parse_result(self, result) -> Any:
        """Parse execution result."""
        try:
            # Handle WASM Result objects
            if hasattr(result, "text"):
                result_str = result.text
            elif hasattr(result, "output"):
                result_str = result.output
            else:
                result_str = str(result)

            if result_str.strip():
                return json.loads(result_str.strip())
            return None
        except json.JSONDecodeError:
            return result_str.strip() if result_str else None

    def _execute_with_restricted_python(self, code: str, start_time: float) -> SecureExecutionResult:
        """Execute code using RestrictedPython."""
        if compile_restricted is None:
            return SecureExecutionResult(
                success=False,
                error="RestrictedPython is not installed",
                execution_time=time.monotonic() - start_time,
            )

        # Compile with restrictions
        compiled_code = compile_restricted(code, "<string>", "exec")
        if compiled_code is None:
            return SecureExecutionResult(
                success=False,
                error="Code contains restricted operations",
                execution_time=time.monotonic() - start_time,
            )

        if np is None or pd is None:
            return SecureExecutionResult(
                success=False,
                error="numpy/pandas are required for RestrictedPython execution but are not installed",
                execution_time=time.monotonic() - start_time,
            )

        # Create safe builtins with import enabled
        safe_builtins_with_import = safe_builtins.copy()
        safe_builtins_with_import["__import__"] = __import__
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

        restricted_globals = {
            "__builtins__": safe_builtins_with_import,
            "__name__": "__main__",
            # Use RestrictedPython's PrintCollector
            "_print_": PrintCollector,
            # Essential guards
            "_getattr_": safer_getattr,
            "_getitem_": default_guarded_getitem,
            "_getiter_": iter,
            "_unpack_sequence_": guarded_unpack_sequence,
            "_iter_unpack_sequence_": guarded_iter_unpack_sequence,
            "_write_": lambda x: x,
            # Pre-import safe modules
            "pandas": pd,
            "pd": pd,
            "numpy": np,
            "np": np,
            "json": json,
            "math": math,
            "statistics": statistics,
            "datetime": datetime,
            "timedelta": timedelta,
        }

        # Capture output
        old_stdout = sys.stdout
        captured_output = io.StringIO()
        sys.stdout = captured_output

        try:
            exec(compiled_code, restricted_globals)
            # Collect output from PrintCollector
            try:
                output = captured_output.getvalue() or restricted_globals.get("_print", lambda: "")()
            except (ValueError, TypeError, RuntimeError):
                output = captured_output.getvalue()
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
        finally:
            sys.stdout = old_stdout
