"""Prompt builders for the Model Election tool."""

from __future__ import annotations

from typing import Any, Literal

from framework.llm.response_formats import strict_json_schema
from tools.internal._model_council_prompts import _render_cast_list, _render_transcript

BallotType = Literal["true_false", "single_choice", "multi_choice"]


def render_ballot_question(question: str, ballot_type: str, options: list[str]) -> str:
    options_text = "\n".join(f"  - {option}" for option in options)
    return (
        f"BALLOT QUESTION:\n{question}\n\n"
        f"BALLOT TYPE: {ballot_type}\n\n"
        "VALID BALLOT OPTIONS:\n"
        f"{options_text}\n\n"
        "The panel may discuss tradeoffs, but every final vote must use only the listed option text."
    )


def build_vote_prompt(
    *,
    question: str,
    ballot_type: str,
    options: list[str],
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    member: dict[str, str],
) -> str:
    answer_shape = (
        "an array of one or more selected option strings"
        if ballot_type == "multi_choice"
        else "one selected option string"
    )
    return (
        f"YOU ARE {member['name']}.\n"
        f"YOUR ASSIGNED PERSONALITY / POV: {member['pov']}\n"
        f"YOUR DELIBERATION STYLE: {member['deliberation_style']}.\n\n"
        "You have finished deliberating with the Model Election panel. Cast your final vote now.\n\n"
        f"{render_ballot_question(question, ballot_type, options)}\n\n"
        "PANEL MEMBERS:\n"
        f"{_render_cast_list(cast)}\n\n"
        "DELIBERATION TRANSCRIPT:\n"
        f"{_render_transcript(transcript)}\n\n"
        "Rules:\n"
        f"- vote must be {answer_shape}.\n"
        "- Use exact option text from VALID BALLOT OPTIONS.\n"
        "- Do not include rationale, commentary, confidence, or extra fields.\n\n"
        "Return ONLY valid JSON matching the requested schema."
    )


def build_vote_response_format(ballot_type: str, options: list[str]) -> dict[str, Any]:
    vote_schema: dict[str, Any]
    if ballot_type == "multi_choice":
        vote_schema = {
            "type": "array",
            "items": {"type": "string", "enum": options},
            "minItems": 1,
            "maxItems": len(options),
        }
    else:
        vote_schema = {"type": "string", "enum": options}

    return strict_json_schema(
        "model_election_vote",
        properties={"vote": vote_schema},
        required=["vote"],
    )
