"""Discover exported sandbox tools via ``deno doc --json``."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from typing import Any, NoReturn

from framework.tools.sandbox.bundle import materialize_sandbox_bundle, sandbox_bundle_config_path
from framework.tools.sandbox.deno_argv import require_deno_executable
from framework.tools.sandbox.import_policy import sandbox_import_restriction_flags


class DenoDiscoverError(ValueError):
    """Raised when ``deno doc`` discovery fails."""


class DenoValidationUnavailable(DenoDiscoverError):
    """The structural validator could not run; the draft may be retried."""


_UNSUPPORTED_TAG_RE = re.compile(r"^@([A-Za-z0-9_.-]+)(?:\s+(.*))?$")


def discover_exported_tools_from_source(source: str, *, filename: str = "module.ts") -> list[dict[str, Any]]:
    """Return raw tool discovery payloads parsed from Deno's documentation JSON."""
    if not source.strip():
        raise DenoDiscoverError("source cannot be blank")

    suffix = ".ts"
    if filename.endswith(".js"):
        suffix = ".js"
    elif filename.endswith(".tsx"):
        suffix = ".tsx"
    elif filename.endswith(".mts"):
        suffix = ".mts"

    module_basename = f"module{suffix}"

    with tempfile.TemporaryDirectory(prefix="agentflow-deno-discover-") as tmp_dir:
        materialize_sandbox_bundle(bundle_dir=tmp_dir, source=source, module_basename=module_basename)
        module_path = os.path.join(tmp_dir, module_basename)
        bundle_config = sandbox_bundle_config_path(tmp_dir)

        try:
            deno_path = require_deno_executable()
        except FileNotFoundError as exc:
            raise DenoValidationUnavailable(
                "Tool validation is unavailable. Please retry when Deno is available."
            ) from exc

        # Documentation discovery recovers from some invalid function bodies.
        # The lint parser checks the entire module without executing or type-checking it.
        _validate_module_syntax(deno_path, module_path)

        doc_argv = [deno_path, "doc", "--json", *sandbox_import_restriction_flags()]
        if bundle_config is not None:
            doc_argv.extend(["--import-map", bundle_config])
        doc_argv.append(module_path)

        completed = _run_deno(doc_argv)
        if completed.returncode != 0:
            _raise_discovery_error(completed.stderr or completed.stdout or "deno doc failed", module_path)

        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise DenoDiscoverError("deno doc returned invalid JSON") from exc

    return _extract_exported_functions(payload)


def _run_deno(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    except OSError as exc:
        raise DenoValidationUnavailable("Tool validation is unavailable. Please retry when Deno is available.") from exc
    except subprocess.TimeoutExpired as exc:
        raise DenoValidationUnavailable("Tool validation timed out. Please retry.") from exc


def _validate_module_syntax(deno_path: str, module_path: str) -> None:
    completed = _run_deno([deno_path, "lint", "--json", "--no-config", "--deny-import", module_path])
    # Deno 2.8 reports some parse failures as stderr warnings with exit status zero.
    if "SyntaxError:" in completed.stderr:
        _raise_discovery_error(completed.stderr, module_path)

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        _raise_discovery_error(completed.stderr or "deno lint returned invalid JSON", module_path, cause=exc)

    if not isinstance(payload, dict) or not isinstance(payload.get("errors"), list):
        raise DenoDiscoverError("deno lint JSON is missing errors")
    if payload["errors"]:
        error = payload["errors"][0]
        if not isinstance(error, dict) or not isinstance(error.get("message"), str):
            raise DenoDiscoverError("deno lint returned invalid error details")
        _raise_discovery_error(error["message"], module_path)
    # Style diagnostics can set exit status one, but are not tool syntax errors.
    if completed.returncode not in (0, 1) or (completed.returncode == 1 and not payload.get("diagnostics")):
        _raise_discovery_error(completed.stderr or "deno lint failed", module_path)


def _raise_discovery_error(message: str, module_path: str, *, cause: Exception | None = None) -> NoReturn:
    message = message.strip()
    syntax_error = re.search(r"SyntaxError: ([^\n]+)", message)
    if syntax_error:
        location = re.search(re.escape(module_path) + r":(\d+):(\d+)", message)
        position = f" at line {location[1]}, column {location[2]}" if location else ""
        message = f"JavaScript syntax error{position}: {syntax_error[1]}. Correct the function and validate again."
    raise DenoDiscoverError(message) from cause


def _extract_exported_functions(payload: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = payload.get("nodes")
    if not isinstance(nodes, dict):
        raise DenoDiscoverError("deno doc JSON is missing nodes")

    tools: list[dict[str, Any]] = []
    for node in nodes.values():
        if not isinstance(node, dict):
            continue
        symbols = node.get("symbols")
        if not isinstance(symbols, list):
            continue
        for symbol in symbols:
            if not isinstance(symbol, dict):
                continue
            export_name = symbol.get("name")
            if not isinstance(export_name, str) or not export_name:
                continue
            declarations = symbol.get("declarations")
            if not isinstance(declarations, list):
                continue
            for declaration in declarations:
                if not isinstance(declaration, dict):
                    continue
                if declaration.get("declarationKind") != "export":
                    continue
                if declaration.get("kind") != "function":
                    continue
                function_def = declaration.get("def")
                if not isinstance(function_def, dict):
                    continue
                tools.append(
                    {
                        "export_name": export_name,
                        "jsdoc": declaration.get("jsDoc") if isinstance(declaration.get("jsDoc"), dict) else {},
                        "params": function_def.get("params") if isinstance(function_def.get("params"), list) else [],
                        "is_async": bool(function_def.get("isAsync")),
                    }
                )
                break

    if not tools:
        raise DenoDiscoverError("No exported functions found in source")
    return tools


def parse_unsupported_jsdoc_tag(value: str) -> tuple[str, str | None]:
    match = _UNSUPPORTED_TAG_RE.match(value.strip())
    if match is None:
        return value.strip(), None
    return match.group(1), (match.group(2) or "").strip() or None


__all__ = ["DenoDiscoverError", "discover_exported_tools_from_source", "parse_unsupported_jsdoc_tag"]
