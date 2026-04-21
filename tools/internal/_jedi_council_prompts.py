"""
Prompt builders for the Jedi Council tool.

Three distinct prompts:
1. Casting — one LLM call that returns structured JSON (cast roster)
2. Debater turn — per-Jedi, per-round prompt rendered with the transcript so far
3. Synthesis — one final LLM call that consolidates the deliberation

Kept separate from the orchestration loop so copy changes don't require touching
the control flow. All prompts are plain functions returning strings.
"""

from __future__ import annotations

from typing import Any

from tools.internal._jedi_council_personas import (
    JEDI_ROSTER,
    MODEL_POOL,
    POV_EXAMPLES,
)

# ---------------------------------------------------------------------------
# Casting
# ---------------------------------------------------------------------------


def build_casting_prompt(question: str, council_size: int) -> str:
    """Build the casting prompt. Returns a single user message body.

    The LLM must output strict JSON matching ``CASTING_RESPONSE_FORMAT`` below.
    """
    roster_bullets = "\n".join(f"  - {name}" for name in JEDI_ROSTER)
    model_bullets = "\n".join(f"  - {m}" for m in MODEL_POOL)
    pov_bullets = "\n".join(f"  - {p}" for p in POV_EXAMPLES)

    return (
        "You are casting a Jedi Council — a panel of diverse reasoners who will "
        "debate the question below and converge on a well-reasoned answer.\n\n"
        f"QUESTION TO DEBATE:\n{question}\n\n"
        f"Pick exactly {council_size} Jedi from this roster (no duplicates):\n"
        f"{roster_bullets}\n\n"
        "For each Jedi, assign:\n"
        "- pov: a one-sentence perspective tailored to THIS specific question. "
        "Each POV must be genuinely different from the others — not rephrasings "
        "of the same take. Examples of archetypes (feel free to invent new ones):\n"
        f"{pov_bullets}\n\n"
        "- model: one model ID from this pool. Prefer provider diversity — if "
        "council_size is 3, try to pick three distinct providers. Pool:\n"
        f"{model_bullets}\n\n"
        "Return ONLY valid JSON matching this schema exactly:\n"
        '{"cast": [{"name": "Master X", "pov": "...", "model": "provider/model"}, ...]}'
    )


# Strict JSON schema handed to the LLM as ``response_format``.
CASTING_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "jedi_cast",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "cast": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "name": {"type": "string"},
                            "pov": {"type": "string"},
                            "model": {"type": "string"},
                        },
                        "required": ["name", "pov", "model"],
                    },
                },
            },
            "required": ["cast"],
        },
    },
}


# ---------------------------------------------------------------------------
# Debater turn
# ---------------------------------------------------------------------------


def _render_cast_list(cast: list[dict[str, str]]) -> str:
    return "\n".join(f"  - {j['name']} — {j['pov']}" for j in cast)


def _render_transcript(turns: list[dict[str, Any]]) -> str:
    if not turns:
        return "(no one has spoken yet — you are opening the debate)"
    lines = []
    for t in turns:
        lines.append(f"[Round {t['round']}] {t['jedi']} ({t['pov']}):")
        lines.append(f"  {t['argument']}")
    return "\n".join(lines)


def build_debater_user_prompt(
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    round_num: int,
    total_rounds: int,
) -> str:
    is_final = round_num == total_rounds
    convergence_rule = (
        "\n- This is the FINAL round. Begin converging: name what the Council agrees "
        "on and what remains genuinely contested. Do not introduce brand new lines "
        "of argument unless truly necessary."
        if is_final
        else ""
    )
    return (
        f"QUESTION:\n{question}\n\n"
        "COUNCIL MEMBERS:\n"
        f"{_render_cast_list(cast)}\n\n"
        "DELIBERATION SO FAR:\n"
        f"{_render_transcript(transcript)}\n\n"
        f"This is round {round_num} of {total_rounds}. It is your turn to speak.\n\n"
        "RULES:\n"
        "- Directly engage with specific points others made — name them, agree, "
        "disagree, refine. Do not restate the question.\n"
        "- If you agree with someone, say why briefly and push the point further.\n"
        "- If you disagree, explain the specific point of divergence and what you'd "
        "propose instead.\n"
        "- Keep it tight: 2-4 sentences. This is a deliberation, not an essay."
        f"{convergence_rule}\n\n"
        "Speak now — just your contribution, no preamble, no name tag."
    )


# ---------------------------------------------------------------------------
# Synthesis
# ---------------------------------------------------------------------------


def build_synthesis_prompt(
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
) -> str:
    return (
        "You are the Chair of the Jedi Council. The Council has deliberated on this "
        "question:\n\n"
        f"QUESTION:\n{question}\n\n"
        "COUNCIL MEMBERS:\n"
        f"{_render_cast_list(cast)}\n\n"
        "FULL TRANSCRIPT:\n"
        f"{_render_transcript(transcript)}\n\n"
        "Synthesize a single well-reasoned answer for the user:\n"
        "1. Lead with the recommendation or answer — plain, direct.\n"
        "2. Capture the strongest arguments from each member that informed it. "
        "Name the members when citing their reasoning.\n"
        "3. If any disagreements remain unresolved, name them honestly — don't "
        "paper over them.\n"
        "4. Be concise. This is the answer the user sees; respect their time.\n\n"
        "Write in clear prose, no bullet lists unless truly needed. No preamble."
    )
