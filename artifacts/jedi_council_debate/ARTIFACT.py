from typing import Any

from framework.artifacts import artifact


@artifact(
    type="jedi_council_debate",
    label="Jedi Council",
    icon="chats",
    default_status="Complete",
    streaming_status="Deliberating",
    description="A multi-LLM deliberation from the Jedi Council tool.",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    # Tool-driven artifact (content arrives via ArtifactService.update_artifact_content
    # imperatively); the LLM never emits a matching XML tag.
    cast = content.get("cast") or []
    turns = content.get("turns") or []
    synthesis = content.get("synthesis") or ""
    return {
        "question": content.get("question", "?"),
        "council_names": [j.get("name") for j in cast if isinstance(j, dict)],
        "turn_count": len(turns),
        "phase": content.get("phase"),
        "synthesis_preview": synthesis[:240] if isinstance(synthesis, str) else "",
    }
