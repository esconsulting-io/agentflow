"""User-visible output from a SugarBun tool that explicitly publishes its return value.

Set result_artifact="runtime_result" in a tool configuration only when the entire successful JSON return
value is suitable for the conversation. The call then returns {result, artifact_ids}. Source, arguments and
exceptions remain private. The default tool contract is unchanged.
"""

from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.bundled.artifacts.runtime_result.content import RuntimeResult


@artifact(
    name="runtime_result",
    label="Runtime Result",
    icon="code_bracket",
    default_status="Ready",
    in_progress_status="Running",
    supports_streaming=False,
    display_mode="panel",
    llm_authored=False,
    content_schema=RuntimeResult,
    description="A saved result published by a SugarBun tool. Present its returned artifact ID by reference.",
    agent=[],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """Use `<artifact ref="art_xxx" />` with the exact ID in artifact_ids. Never invent a run or its result."""
    if not content:
        return {"title": "Runtime Result", "subtitle": None}
    language = "JavaScript" if content["language"] == "javascript" else "TypeScript"
    return {"title": f"{language} result", "status": content["status"]}
