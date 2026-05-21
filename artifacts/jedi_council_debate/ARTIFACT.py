from typing import Any

from framework.artifacts import artifact


@artifact(
    artifact_type="jedi_council_debate",
    label="Jedi Council",
    icon="chats",
    default_status="Complete",
    in_progress_status="Deliberating",
    auto_open="on_output",
    supports_streaming=False,
    description="A multi-LLM deliberation from the Jedi Council tool.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    # Tool-driven artifact (content arrives via ArtifactService.update_artifact_content
    # imperatively); the LLM never emits a matching XML tag.
    cast = content.get("cast") or []
    turns = content.get("turns") or []
    synthesis = content.get("synthesis") or ""
    raw_question = content.get("question")
    question = raw_question.strip() if isinstance(raw_question, str) and raw_question.strip() else None
    title = question or "Council deliberation"
    phase = content.get("phase")
    return {
        "title": title,
        "subtitle": f"Phase: {phase}" if phase else None,
        "question": question,
        "council_names": [j.get("name") for j in cast if isinstance(j, dict)],
        "turn_count": len(turns),
        "phase": phase,
        "synthesis_preview": synthesis[:240] if isinstance(synthesis, str) else "",
    }
