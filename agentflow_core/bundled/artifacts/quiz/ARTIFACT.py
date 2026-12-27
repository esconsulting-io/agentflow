from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import QuizContent, summarize_visual


@artifact(
    name="quiz",
    label="Quiz",
    icon="checklist",
    default_status="Ready",
    in_progress_status="Writing",
    supports_streaming=False,
    display_mode="inline",
    content_schema=QuizContent,
    description="Present questions with explicitly supplied answers; answers remain local to the viewer. Saved inline in the conversation.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("quiz", content)
