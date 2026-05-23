"""
Python Runner Tool

Execute arbitrary Python code in a controlled subprocess, scoped to a workspace directory.

Notes:
- This tool is intended for file I/O workflows (read/write within a workspace).
- It is separate from the RestrictedPython-based `python_analysis` tool.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
import shlex
import subprocess
import sys
from typing import Any
import uuid

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _ensure_workspace_dir(workspace_dir: str | None) -> str:
    p = Path(workspace_dir) if workspace_dir else Path("uploads/workspaces") / uuid.uuid4().hex[:8]
    p.mkdir(parents=True, exist_ok=True)
    return str(p)


def _workspace_child_path(base_dir: str, relative_path: str) -> Path:
    base = Path(base_dir).resolve()
    dest = (base / relative_path).resolve()
    if not dest.is_relative_to(base):
        raise ValueError(f"Path traversal attempt blocked: {relative_path}")
    return dest


def _validate_runner_filename(filename: str | None) -> str:
    if filename is None:
        return "analysis.py"
    if not isinstance(filename, str) or not filename:
        raise ValueError("filename must be a non-empty relative path")
    return filename


def _validate_positive_int(value: int, *, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")
    return value


def _write_files(base_dir: str, files: dict[str, str] | None) -> None:
    if files is None:
        return
    if not isinstance(files, dict):
        raise ValueError("files must be a mapping of relative paths to string contents")
    for rel_path, content in files.items():
        if not isinstance(rel_path, str) or not rel_path:
            raise ValueError("files keys must be non-empty relative paths")
        if not isinstance(content, str):
            raise ValueError("files values must be strings")
        dest = _workspace_child_path(base_dir, rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)


def _truncate_output(stdout: str, stderr: str, limit: int) -> tuple[str, str, bool]:
    truncated = False
    if len(stdout) > limit:
        stdout = stdout[:limit]
        truncated = True
    if len(stderr) > limit:
        stderr = stderr[:limit]
        truncated = True
    return stdout, stderr, truncated


def _collect_artifacts(base_dir: str) -> dict[str, Any]:
    artifacts = []
    base = Path(base_dir)
    for path in base.rglob("*"):
        if path.is_file():
            rel = path.relative_to(base)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            artifacts.append({"path": str(rel), "size": size})
    return {"count": len(artifacts), "files": artifacts}


# @tool(
#     agent=MAIN_AGENT_NAME,
#     name="python_runner",
#     label="Run Python",
#     description="Run Python code in a subprocess scoped to a workspace directory. Supports reading/writing files.",
#     tags=["data", "python", "runner", "workspace"],
#     group="data_analysis",
#     icon="python_brand",
# )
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
    ws_dir = _ensure_workspace_dir(workspace_dir)
    try:
        runner_filename = _validate_runner_filename(filename)
        timeout_seconds = _validate_positive_int(timeout, field_name="timeout")
        output_char_limit = _validate_positive_int(max_output_chars, field_name="max_output_chars")

        # Materialize auxiliary files
        _write_files(ws_dir, files)

        # Ensure a basic outputs directory exists for convenience
        with contextlib.suppress(Exception):
            Path(ws_dir, "outputs").mkdir(parents=True, exist_ok=True)

        # Write the main code file
        script_path = _workspace_child_path(ws_dir, runner_filename)
        script_path.parent.mkdir(parents=True, exist_ok=True)
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)

        # Execute in subprocess with captured output
        cmd = [sys.executable, str(script_path.relative_to(Path(ws_dir).resolve()))]
        logger.info(f"Running python_runner: {shlex.join(cmd)} in {ws_dir}")
        try:
            proc = subprocess.run(
                cmd,
                cwd=ws_dir,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as e:
            stdout = e.stdout or ""
            stderr = e.stderr or ""
            stdout, stderr, truncated = _truncate_output(stdout, stderr, output_char_limit)
            return {
                "status": "error",
                "message": f"Execution timed out after {timeout_seconds}s",
                "stdout": stdout,
                "stderr": stderr,
                "workspace_dir": ws_dir,
                "artifacts": _collect_artifacts(ws_dir) if save_artifacts else None,
                "output_truncated": truncated,
                "output_char_limit": output_char_limit,
            }

        status = "success" if proc.returncode == 0 else "error"
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        stdout, stderr, truncated = _truncate_output(stdout, stderr, output_char_limit)
        result: dict[str, Any] = {
            "status": status,
            "stdout": stdout,
            "stderr": stderr,
            "return_code": proc.returncode,
            "workspace_dir": ws_dir,
            "output_truncated": truncated,
            "output_char_limit": output_char_limit,
        }

        if save_artifacts:
            result["artifacts"] = _collect_artifacts(ws_dir)

        if status == "error" and not result.get("stderr"):
            result["message"] = "Process failed without stderr output"

        return result

    except (OSError, RuntimeError, ValueError) as e:
        logger.error(f"python_runner failed: {e}")
        return {
            "status": "error",
            "message": f"Runner failed: {str(e)}",
            "workspace_dir": ws_dir,
        }
