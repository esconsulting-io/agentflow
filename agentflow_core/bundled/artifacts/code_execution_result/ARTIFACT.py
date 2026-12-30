"""An execute_code run presented through the ordinary artifact reference flow."""

from __future__ import annotations

import json
from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.bundled.artifacts.code_execution_result.content import CodeExecutionResult

_PREVIEW_CHARS = 2_000


def _preview(text: str) -> str:
    text = text.strip()
    if len(text) <= _PREVIEW_CHARS:
        return text
    return text[:_PREVIEW_CHARS].rstrip() + "\n..."


def _subtitle(content: dict[str, Any]) -> str:
    seconds = content["execution_time"]
    runtime = f"{seconds * 1000:.0f} ms" if seconds < 1 else f"{seconds:.2f} s"
    dataset = content["dataset"]
    if dataset is None:
        return runtime
    return f"{dataset['rows']:,} row{'s' if dataset['rows'] != 1 else ''} from {dataset['cache_id']} · {runtime}"


@artifact(
    name="code_execution_result",
    label="Code Result",
    icon="code_bracket",
    default_status="Ready",
    in_progress_status="Running",
    supports_streaming=False,
    display_mode="panel",
    llm_authored=False,
    content_schema=CodeExecutionResult,
    description="An execute_code run: the code, its stdout and its result or error, produced by execute_code.",
    agent=[],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """Present a code run using `<artifact ref="art_xxx" />` with its execute_code-returned artifact ID.

    execute_code creates this artifact for every run that reaches the sandbox, including runs whose code raised.
    Never author a code_execution_result tag or invent an artifact ID.
    """
    if not content:
        return {"title": "Code Result", "subtitle": None}
    language = {"python": "Python", "javascript": "JavaScript"}[content["language"]]
    failed = content["status"] == "error"
    return {
        "title": f"{language} execution",
        "subtitle": _subtitle(content),
        "status": content["status"],
        "code_preview": _preview(content["code"]),
        "stdout_preview": _preview(content["stdout"]),
        "result_preview": None if failed else _preview(json.dumps(content["result"], ensure_ascii=False, indent=2)),
        "error_preview": _preview(content["error"]) if failed else None,
    }
