from typing import Any

from framework.artifacts import artifact


@artifact(
    required_tools=("model_election",),
    name="model_election",
    label="Model Election",
    icon="check_circle",
    default_status="Complete",
    in_progress_status="Voting",
    auto_open="on_complete",
    supports_streaming=False,
    llm_authored=False,
    description="A deliberated multi-LLM vote with a final tally, produced by the Model Election tool. Written imperatively by the tool; the model never authors its XML.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """
    **Model Election:** Produced only by the `model_election` tool. Call that tool when the user wants a deliberated
    model vote, option ranking, or panel decision with a final tally.

    Do not emit `<model_election>`, `<model_election ref="...">`, or hand-written ballot JSON. The tool creates and
    updates the artifact while it casts members, streams deliberation, collects votes, and tallies winners.
    """
    # Tool-driven artifact. Content is written by the model_election tool as it
    # casts the panel, streams deliberation turns, collects votes, and tallies.
    raw_question = content.get("question")
    question = raw_question.strip() if isinstance(raw_question, str) and raw_question.strip() else None
    cast = content.get("cast") or []
    turns = content.get("turns") or []
    votes = content.get("votes") or []
    tally = content.get("tally")
    phase = content.get("phase")
    ballot_type = content.get("ballot_type")
    options = content.get("options")
    winners = tally.get("winners") if isinstance(tally, dict) else None
    winner_text = ", ".join(winners) if isinstance(winners, list) and winners else None
    subtitle = f"Winner: {winner_text}" if winner_text else (f"Phase: {phase}" if phase else None)

    return {
        "title": question or "Model Election",
        "subtitle": subtitle,
        "question": question,
        "ballot_type": ballot_type if isinstance(ballot_type, str) else None,
        "options": options if isinstance(options, list) else None,
        "council_names": [member.get("name") for member in cast if isinstance(member, dict)],
        "turn_count": len(turns),
        "vote_count": len(votes),
        "phase": phase,
        "tally": tally if isinstance(tally, dict) else None,
        "preview": [
            f"{turn.get('speaker', '?')}: {str(turn.get('argument') or '')[:120]}"
            for turn in turns[:5]
            if isinstance(turn, dict)
        ],
    }
