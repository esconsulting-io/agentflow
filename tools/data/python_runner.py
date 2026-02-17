"""
Python Runner Tool

Execute arbitrary Python code in a controlled subprocess, scoped to a workspace directory.

Notes:
- This tool is intended for file I/O workflows (read/write within a workspace).
- It is separate from the RestrictedPython-based `python_analysis` tool.
"""

from __future__ import annotations

import contextlib
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any

from config.settings import MASTER_AGENT_NAME
from framework.decorators import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _ensure_workspace_dir(workspace_dir: str | None) -> str:
    p = Path(workspace_dir) if workspace_dir else Path("uploads/workspaces") / uuid.uuid4().hex[:8]
    p.mkdir(parents=True, exist_ok=True)
    return str(p)


def _write_files(base_dir: str, files: dict[str, str] | None) -> None:
    if not files:
        return
    base = Path(base_dir).resolve()
    for rel_path, content in files.items():
        dest = (base / rel_path).resolve()
        # Prevent directory traversal - ensure dest is within base directory
        if not str(dest).startswith(str(base) + "/") and dest != base:
            raise ValueError(f"Path traversal attempt blocked: {rel_path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)


def _collect_artifacts(base_dir: str) -> dict[str, Any]:
    artifacts = []
    base = Path(base_dir)
    for path in base.rglob("*"):
        if path.is_file():
            rel = path.relative_to(base)
            try:
                size = path.stat().st_size
            except Exception:
                size = 0
            artifacts.append({"path": str(rel), "size": size})
    return {"count": len(artifacts), "files": artifacts}


@tool(
    agent=MASTER_AGENT_NAME,
    name="python_runner",
    label="Run Python",
    description="Run Python code in a subprocess scoped to a workspace directory. Supports reading/writing files.",
    tags=["data", "python", "runner", "workspace"],
    group="data_analysis",
    icon="python_brand",
)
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
        # Materialize auxiliary files
        _write_files(ws_dir, files)

        # Ensure a basic outputs directory exists for convenience
        with contextlib.suppress(Exception):
            Path(ws_dir, "outputs").mkdir(parents=True, exist_ok=True)

        # Write the main code file
        script_path = Path(ws_dir) / (filename or "analysis.py")
        script_path.parent.mkdir(parents=True, exist_ok=True)
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(code)

        # Execute in subprocess with captured output
        cmd = ["python3", str(script_path.name)]
        logger.info(f"Running python_runner: {shlex.join(cmd)} in {ws_dir}")
        try:
            proc = subprocess.run(
                cmd,
                cwd=ws_dir,
                capture_output=True,
                text=True,
                timeout=max(1, int(timeout)),
            )
        except subprocess.TimeoutExpired as e:
            stdout = e.stdout or ""
            stderr = e.stderr or ""
            truncated = False
            if max_output_chars and max_output_chars > 0:
                if len(stdout) > max_output_chars:
                    stdout = stdout[:max_output_chars]
                    truncated = True
                if len(stderr) > max_output_chars:
                    stderr = stderr[:max_output_chars]
                    truncated = True
            return {
                "status": "error",
                "message": f"Execution timed out after {timeout}s",
                "stdout": stdout,
                "stderr": stderr,
                "workspace_dir": ws_dir,
                "artifacts": _collect_artifacts(ws_dir) if save_artifacts else None,
                "output_truncated": truncated,
                "output_char_limit": max_output_chars,
            }

        status = "success" if proc.returncode == 0 else "error"
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        truncated = False
        if max_output_chars and max_output_chars > 0:
            if len(stdout) > max_output_chars:
                stdout = stdout[:max_output_chars]
                truncated = True
            if len(stderr) > max_output_chars:
                stderr = stderr[:max_output_chars]
                truncated = True
        result: dict[str, Any] = {
            "status": status,
            "stdout": stdout,
            "stderr": stderr,
            "return_code": proc.returncode,
            "workspace_dir": ws_dir,
            "output_truncated": truncated,
            "output_char_limit": max_output_chars,
        }

        if save_artifacts:
            result["artifacts"] = _collect_artifacts(ws_dir)

        if status == "error" and not result.get("stderr"):
            result["message"] = "Process failed without stderr output"

        return result

    except Exception as e:
        logger.error(f"python_runner failed: {e}")
        return {
            "status": "error",
            "message": f"Runner failed: {str(e)}",
            "workspace_dir": ws_dir,
        }
