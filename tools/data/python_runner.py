"""
Python Runner Tool

Execute arbitrary Python code in a controlled subprocess, scoped to a workspace directory.

Notes:
- This tool is intended for file I/O workflows (read/write within a workspace).
- It is separate from the RestrictedPython-based `python_analysis` tool.
"""

from __future__ import annotations

import uuid
import shlex
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional
from config.settings import MASTER_AGENT_NAME

from framework.decorators import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def _ensure_workspace_dir(workspace_dir: Optional[str]) -> str:
    if workspace_dir:
        p = Path(workspace_dir)
    else:
        p = Path("uploads/workspaces") / uuid.uuid4().hex[:8]
    p.mkdir(parents=True, exist_ok=True)
    return str(p)


def _write_files(base_dir: str, files: Optional[Dict[str, str]]) -> None:
    if not files:
        return
    base = Path(base_dir)
    for rel_path, content in files.items():
        dest = base / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)


def _collect_artifacts(base_dir: str) -> Dict[str, Any]:
    artifacts = []
    base = Path(base_dir)
    for path in base.rglob("*"):
        if path.is_file():
            rel = path.relative_to(base)
            try:
                size = path.stat().st_size
            except Exception:
                size = 0
            artifacts.append({
                "path": str(rel),
                "size": size
            })
    return {
        "count": len(artifacts),
        "files": artifacts
    }


@tool(
    agent=MASTER_AGENT_NAME,
    name="python_runner",
    description="Run Python code in a subprocess scoped to a workspace directory. Supports reading/writing files.",
    tags=["data", "python", "runner", "workspace"],
    group="data_analysis",
    icon="python_brand"
)
def python_runner(
    code: str,
    workspace_dir: Optional[str] = None,
    filename: Optional[str] = "analysis.py",
    files: Optional[Dict[str, str]] = None,
    timeout: int = 60,
    save_artifacts: bool = True
) -> Dict[str, Any]:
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
        try:
            Path(ws_dir, "outputs").mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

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
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=max(1, int(timeout))
            )
        except subprocess.TimeoutExpired as e:
            return {
                "status": "error",
                "message": f"Execution timed out after {timeout}s",
                "stdout": e.stdout or "",
                "stderr": e.stderr or "",
                "workspace_dir": ws_dir,
                "artifacts": _collect_artifacts(ws_dir) if save_artifacts else None
            }

        status = "success" if proc.returncode == 0 else "error"
        result: Dict[str, Any] = {
            "status": status,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "return_code": proc.returncode,
            "workspace_dir": ws_dir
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
            "workspace_dir": ws_dir
        }


