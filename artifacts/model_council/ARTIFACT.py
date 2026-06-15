from typing import Any

from framework.artifacts import artifact


@artifact(
    artifact_type="model_council",
    label="Model Council",
    icon="chats",
    default_status="Complete",
    in_progress_status="Deliberating",
    auto_open="on_output",
    supports_streaming=False,
    description="A multi-LLM deliberation from the Model Council tool.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    # Tool-driven artifact (content arrives via ArtifactService.update_artifact_content
    # imperatively); the LLM never emits a matching XML tag.
    cast = content.get("cast") or []
    turns = content.get("turns") or []
    synthesis = content.get("synthesis") or ""
    raw_question = content.get("question")
    question = raw_question.strip() if isinstance(raw_question, str) and raw_question.strip() else None
    rounds = content.get("rounds")
    max_turns = content.get("max_turns")
    orchestration_mode = content.get("orchestration_mode")
    deliberation_style = content.get("deliberation_style")
    judgment_type = content.get("judgment_type")
    title = question or "Council deliberation"
    phase = content.get("phase")
    return {
        "title": title,
        "subtitle": f"Phase: {phase}" if phase else None,
        "question": question,
        "rounds": rounds if isinstance(rounds, int) and not isinstance(rounds, bool) else None,
        "max_turns": max_turns if isinstance(max_turns, int) and not isinstance(max_turns, bool) else None,
        "orchestration_mode": orchestration_mode if isinstance(orchestration_mode, str) else None,
        "deliberation_style": deliberation_style if isinstance(deliberation_style, str) else None,
        "judgment_type": judgment_type if isinstance(judgment_type, list) else None,
        "council_names": [member.get("name") for member in cast if isinstance(member, dict)],
        "turn_count": len(turns),
        "phase": phase,
        "synthesis_preview": synthesis[:240] if isinstance(synthesis, str) else "",
        "rapporteur": content.get("rapporteur") if isinstance(content.get("rapporteur"), dict) else None,
    }
