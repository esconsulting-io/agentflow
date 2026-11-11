"""
Python Runner Tool

Execute arbitrary Python code in a controlled subprocess, scoped to a workspace directory.

Notes:
- This tool is intended for file I/O workflows (read/write within a workspace).
- It is separate from `python_analysis`, which runs Python on Pyodide inside the Deno sandbox.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
from typing import Any
import uuid

from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.validation import require_int_range

logger = get_logger()

_DEFAULT_WORKSPACE_ROOT = Path("uploads/workspaces")
_DEFAULT_FILENAME = "analysis.py"
_MAX_TIMEOUT_SECONDS = 300
_MAX_OUTPUT_CHARS = 100_000
_MAX_MATERIALIZED_FILES = 100
_MAX_FILE_CONTENT_CHARS = 1_000_000
_MAX_ARTIFACT_FILES = 200


def _ensure_workspace_dir(workspace_dir: str | None) -> str:
    if workspace_dir is None:
        p = _DEFAULT_WORKSPACE_ROOT / uuid.uuid4().hex[:8]
    elif not isinstance(workspace_dir, str) or not workspace_dir:
        raise ValueError("workspace_dir must be a non-empty path when provided")
    else:
        p = Path(workspace_dir)
    p.mkdir(parents=True, exist_ok=True)
    return str(p.resolve())


def _resolve_workspace_path(base_dir: str, rel_path: str, *, kind: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError(f"{kind} must be a non-empty relative path")
    if rel_path != rel_path.strip():
        raise ValueError(f"{kind} must be a canonical, unpadded relative path")
    base = Path(base_dir).resolve()
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise ValueError(f"{kind} must be relative to the workspace")
    dest = (base / candidate).resolve()
    try:
        dest.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path traversal attempt blocked: {rel_path}") from exc
    return dest


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=2)
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2)


def _read_limited_output(handle, max_chars: int) -> tuple[str, bool]:
    handle.flush()
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(0)
    data = handle.read(max_chars + 1)
    truncated = size > max_chars or len(data) > max_chars
    if len(data) > max_chars:
        data = data[:max_chars]
    return redact_text(data.decode("utf-8", errors="replace"), max_chars=max_chars), truncated


def _run_python_subprocess(
    cmd: list[str],
    *,
    cwd: str,
    timeout: int,
    max_output_chars: int,
) -> tuple[int | None, str, str, bool, bool]:
    with tempfile.TemporaryFile(mode="w+b") as stdout_file, tempfile.TemporaryFile(mode="w+b") as stderr_file:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=stdout_file,
            stderr=stderr_file,
            start_new_session=True,
        )
        timed_out = False
        try:
            return_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(proc)
            return_code = proc.returncode

        stdout, stdout_truncated = _read_limited_output(stdout_file, max_output_chars)
        stderr, stderr_truncated = _read_limited_output(stderr_file, max_output_chars)
        return return_code, stdout, stderr, stdout_truncated or stderr_truncated, timed_out


def _write_files(base_dir: str, files: dict[str, str] | None) -> None:
    if files is None:
        return
    if not isinstance(files, dict):
        raise ValueError("files must be a mapping of relative paths to string contents")
    if not files:
        return
    if len(files) > _MAX_MATERIALIZED_FILES:
        raise ValueError(f"Too many files to materialize; max is {_MAX_MATERIALIZED_FILES}")
    for rel_path, content in files.items():
        if not isinstance(rel_path, str) or not rel_path:
            raise ValueError("files keys must be non-empty relative paths")
        if not isinstance(content, str):
            raise ValueError("files values must be strings")
        if len(content) > _MAX_FILE_CONTENT_CHARS:
            raise ValueError(f"File content for {rel_path!r} exceeds {_MAX_FILE_CONTENT_CHARS} characters")
        dest = _resolve_workspace_path(base_dir, rel_path, kind="file path")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)


def _collect_artifacts(base_dir: str) -> dict[str, Any]:
    artifacts = []
    base = Path(base_dir)
    truncated = False
    for path in base.rglob("*"):
        if path.is_symlink():
            continue
        if path.is_file():
            if len(artifacts) >= _MAX_ARTIFACT_FILES:
                truncated = True
                break
            rel = path.relative_to(base)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            artifacts.append({"path": str(rel), "size": size})
    return {"count": len(artifacts), "files": artifacts, "truncated": truncated, "max_files": _MAX_ARTIFACT_FILES}


def python_runner(
    code: str,
    workspace_dir: str | None = None,
    filename: str | None = "analysis.py",
    files: dict[str, str] | None = None,
    timeout: int = 60,
    max_output_chars: int = 50_000,
    save_artifacts: bool = True,
) -> dict[str, Any]:
    """
    Execute Python code in a subprocess within a workspace directory.

    Args:
        code: Python code to execute.
        workspace_dir: Optional existing workspace directory. If not provided, a new one is created.
        filename: File name to save the code as (default: analysis.py).
        files: Optional mapping of relative file paths to file contents to materialize before execution.
        timeout: Execution timeout in seconds (default: 60).
        save_artifacts: Whether to enumerate artifacts in the workspace after execution.

    Returns:
        Dict containing status, stdout, stderr, workspace_dir, and artifacts metadata when requested.
    """
    ws_dir = ""
    try:
        if not isinstance(code, str) or not code:
            raise ValueError("code must be a non-empty string")
        if not isinstance(save_artifacts, bool):
            raise ValueError("save_artifacts must be true or false")
        timeout = require_int_range(
            timeout,
            field_name="timeout",
            minimum=1,
            maximum=_MAX_TIMEOUT_SECONDS,
        )
        max_output_chars = require_int_range(
            max_output_chars,
            field_name="max_output_chars",
            minimum=1,
            maximum=_MAX_OUTPUT_CHARS,
        )
        ws_dir = _ensure_workspace_dir(workspace_dir)

        # Materialize auxiliary files
        _write_files(ws_dir, files)

        # Ensure a basic outputs directory exists for convenience
        with contextlib.suppress(Exception):
            Path(ws_dir, "outputs").mkdir(parents=True, exist_ok=True)

        # Write the main code file
        script_path = _resolve_workspace_path(
            ws_dir,
            _DEFAULT_FILENAME if filename is None else filename,
            kind="filename",
        )
        script_path.parent.mkdir(parents=True, exist_ok=True)
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)

        # Execute in subprocess with captured output
        script_arg = str(script_path.relative_to(Path(ws_dir).resolve()))
        cmd = [sys.executable, script_arg]
        logger.info(f"Running python_runner: {shlex.join(cmd)} in {ws_dir}")
        return_code, stdout, stderr, output_truncated, timed_out = _run_python_subprocess(
            cmd,
            cwd=ws_dir,
            timeout=timeout,
            max_output_chars=max_output_chars,
        )
        if timed_out:
            details = {
                "stdout": stdout,
                "stderr": stderr,
                "workspace_dir": ws_dir,
                "artifacts": _collect_artifacts(ws_dir) if save_artifacts else None,
                "output_truncated": output_truncated,
                "output_char_limit": max_output_chars,
            }
            raise ToolError(
                f"Execution timed out after {timeout}s",
                tool_name="python_runner",
                details=details,
            )

        status = "success" if return_code == 0 else "error"
        result: dict[str, Any] = {
            "status": status,
            "stdout": stdout,
            "stderr": stderr,
            "return_code": return_code,
            "workspace_dir": ws_dir,
            "output_truncated": output_truncated,
            "output_char_limit": max_output_chars,
        }

        if save_artifacts:
            result["artifacts"] = _collect_artifacts(ws_dir)

        if status == "error":
            message = stderr or "Process failed without stderr output"
            raise ToolError(
                f"Python process failed with return code {return_code}: {message}",
                tool_name="python_runner",
                details=result,
            )

        return result

    except (OSError, RuntimeError, ValueError) as e:
        safe_error = redact_text(str(e), max_chars=1000)
        logger.error(f"python_runner failed: {safe_error}")
        raise ToolError(
            f"Runner failed: {safe_error}",
            tool_name="python_runner",
            details={"workspace_dir": ws_dir},
        ) from e
