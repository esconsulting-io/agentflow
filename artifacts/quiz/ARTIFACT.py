from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import QuizContent, summarize_visual


@artifact(
    name="quiz",
    label="Quiz",
    icon="checklist",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=QuizContent,
    description="Present questions with explicitly supplied answers; answers remain local to the viewer. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("quiz", content)
