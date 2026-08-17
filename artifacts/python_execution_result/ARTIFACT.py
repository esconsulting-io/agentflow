"""Dormant artifact preview contract for future Python execution results."""

from __future__ import annotations

import json
from typing import Any

from framework.artifacts import artifact

_PREVIEW_CHARS = 2_000


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str, indent=2)
    except (TypeError, ValueError):
        return str(value)


def _preview(value: Any, limit: int = _PREVIEW_CHARS) -> str:
    text = _as_text(value).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n..."


def _artifact_count(result: dict[str, Any]) -> int:
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, dict):
        return 0
    count = artifacts.get("count")
    if isinstance(count, int):
        return count
    files = artifacts.get("files")
    return len(files) if isinstance(files, list) else 0


@artifact(
    artifact_type="python_execution_result",
    label="Python Result",
    icon="code_bracket",
    default_status="Completed",
    in_progress_status="Running Python",
    supports_streaming=False,
    display_mode="panel",
    auto_open="on_complete",
    llm_authored=False,
    description=(
        "Dormant preview contract for future sandboxed Python execution results. "
        "Not assigned to agents or cached tools until a safe runner is available."
    ),
    agent=[],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Python Result:** Dormant preview contract for future sandboxed Python execution results.

    This artifact is not assigned to agents and has no producing tool yet. Do not emit `<python_execution_result>` or
    reference it from assistant text until a safe runner owns creation.
    """
    status = result.get("status") if isinstance(result.get("status"), str) else "unknown"
    stdout = result.get("stdout", result.get("output", ""))
    stderr = result.get("stderr", "")
    code = result.get("code_executed", result.get("python_code", result.get("code", "")))
    result_value = result.get("result")
    artifact_count = _artifact_count(result)

    output_text = _as_text(stdout).strip()
    stderr_text = _as_text(stderr).strip()
    result_text = _as_text(result_value).strip()
    has_output = bool(output_text or stderr_text or result_text)
    has_error = status == "error" or bool(stderr_text) or bool(result.get("timed_out"))

    output_bits: list[str] = []
    if output_text:
        output_bits.append(f"{len(output_text):,} stdout char{'s' if len(output_text) != 1 else ''}")
    if stderr_text:
        output_bits.append(f"{len(stderr_text):,} stderr char{'s' if len(stderr_text) != 1 else ''}")
    if result_text:
        output_bits.append("structured result")
    if artifact_count:
        output_bits.append(f"{artifact_count} file{'s' if artifact_count != 1 else ''}")

    return {
        "title": "Python failed" if has_error else "Python completed",
        "subtitle": "; ".join(output_bits) if output_bits else "No output",
        "status": status,
        "source": result.get("source"),
        "filename": result.get("filename"),
        "command": result.get("command"),
        "return_code": result.get("return_code"),
        "timed_out": bool(result.get("timed_out", False)),
        "execution_time": result.get("execution_time"),
        "output_truncated": bool(result.get("output_truncated", False)),
        "output_char_limit": result.get("output_char_limit"),
        "has_code": bool(_as_text(code).strip()),
        "has_output": has_output,
        "has_error": has_error,
        "stdout_preview": _preview(stdout),
        "stderr_preview": _preview(stderr),
        "result_preview": _preview(result_value),
        "code_preview": _preview(code),
        "artifact_count": artifact_count,
    }
