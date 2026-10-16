from typing import Any

from framework.artifacts import artifact


@artifact(
    artifact_type="model_council",
    required_tools=("model_council",),
    required_skills=(),
    label="Model Council",
    icon="chats",
    default_status="Complete",
    in_progress_status="Deliberating",
    auto_open="on_complete",
    supports_streaming=False,
    llm_authored=False,
    new_agent_order=90,
    description="A multi-LLM deliberation produced by the Model Council tool. Written imperatively by the tool; the model never authors its XML.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """
    **Model Council:** Produced only by the `model_council` tool. Call that tool when the user wants a multi-model
    deliberation, debate, or second-opinion panel.

    Do not emit `<model_council>`, `<model_council ref="...">`, or hand-written council JSON. The tool creates and
    updates the artifact while it casts members, streams turns, and writes the synthesis.
    """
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
    }
