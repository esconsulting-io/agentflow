"""
Prompt builders for the Model Council tool.

Five distinct prompts:
1. Casting — one LLM call that returns structured JSON (cast roster)
2. Debater turn — per-member, per-round prompt rendered with the transcript so far
3. Director — optional hidden scheduler that decides who speaks next
4. Synthesis — one final LLM call that consolidates the deliberation
5. Vote — per-member ballot on fixed options, cast instead of a synthesis

Kept separate from the orchestration loop so copy changes don't require touching
the control flow. All prompts are plain functions returning strings.
"""

from __future__ import annotations

from typing import Any

from agentflow_core.first_party.model_council.personas import (
    COUNCIL_ROSTER,
    COURT_JUDGMENT_TYPES,
    DELIBERATION_STYLE_GUIDANCE,
    DELIBERATION_STYLES,
    JUDGMENT_TYPE_LABELS,
    POV_EXAMPLES,
)
from agentflow_core.model_requests.response_formats import strict_json_schema

# ---------------------------------------------------------------------------
# Casting
# ---------------------------------------------------------------------------


def build_casting_prompt(question: str, council_size: int, deliberation_style: str) -> str:
    """Build the casting prompt. Returns a single user message body.

    The LLM must output strict JSON matching ``CASTING_RESPONSE_FORMAT`` below.
    """
    roster_bullets = "\n".join(f"  - {name}" for name in COUNCIL_ROSTER)
    pov_bullets = "\n".join(f"  - {p}" for p in POV_EXAMPLES)
    style_bullets = "\n".join(f"  - {style}: {DELIBERATION_STYLE_GUIDANCE[style]}" for style in DELIBERATION_STYLES)
    requested_style_guidance = DELIBERATION_STYLE_GUIDANCE[deliberation_style]

    return (
        "You are casting a Model Council — a panel of diverse LLM reasoners "
        "wearing famous historical philosopher, mathematician, scientist, and "
        "polymath personas. They will debate the question below and converge "
        "on a well-reasoned answer.\n\n"
        f"QUESTION TO DEBATE:\n{question}\n\n"
        "REQUESTED COUNCIL DELIBERATION STYLE:\n"
        f"{deliberation_style}: {requested_style_guidance}\n\n"
        f"Pick exactly {council_size} council members from this roster (no duplicates):\n"
        f"{roster_bullets}\n\n"
        "For each council member, assign:\n"
        "- name: the historical persona whose temperament best fits the assigned "
        "personality. For example, Socrates can interrogate assumptions, Fermat "
        "can hunt compact proofs, Galileo can test claims against evidence, and "
        "Ada Lovelace can translate systems into executable shape.\n"
        "- pov: a one-sentence personality or perspective tailored to THIS "
        "specific question. Each POV must be genuinely different from the "
        "others — not rephrasings of the same take. Examples of archetypes "
        "(feel free to invent new ones):\n"
        f"{pov_bullets}\n\n"
        "- deliberation_style: one value from this exact list. This is the "
        "member's debate behavior. Use the requested council style as the "
        "center of gravity, but still pick complementary per-member styles "
        "when that creates a sharper council:\n"
        f"{style_bullets}\n\n"
        f"Return ONLY valid JSON with exactly {council_size} entries in "
        '"cast", matching this schema exactly:\n'
        '{"cast": [{"name": "Socrates", "pov": "...", '
        '"deliberation_style": "grounded"}, ...]}'
    )


# Strict JSON schema handed to the LLM as ``response_format``.
CASTING_RESPONSE_FORMAT: dict[str, Any] = strict_json_schema(
    "model_council_cast",
    properties={
        "cast": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string", "enum": COUNCIL_ROSTER},
                    "pov": {"type": "string", "minLength": 1},
                    "deliberation_style": {"type": "string", "enum": DELIBERATION_STYLES},
                },
                "required": ["name", "pov", "deliberation_style"],
            },
        },
    },
    required=["cast"],
)


# ---------------------------------------------------------------------------
# Director
# ---------------------------------------------------------------------------


def build_director_prompt(
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    max_turns: int,
    convene_destination: str = "synthesis",
) -> str:
    """Build the hidden Director prompt for directed orchestration.

    The Director only schedules the next visible speaker or convenes the panel
    for synthesis. It does not provide hidden instructions or rationales.
    """
    return (
        "You are the hidden Director of the Model Council. Your only job is to "
        "decide whether the panel should hear another council member or convene "
        f"for the existing {convene_destination} step.\n\n"
        f"QUESTION:\n{question}\n\n"
        "COUNCIL MEMBERS:\n"
        f"{_render_cast_list(cast)}\n\n"
        "DELIBERATION SO FAR:\n"
        f"{_render_transcript(transcript)}\n\n"
        f"MAX TURNS: {max_turns}\n"
        f"TURNS USED: {len(transcript)}\n\n"
        "Rules:\n"
        "- Return convene_panel=false when another council member should speak.\n"
        "- Return convene_panel=true when the panel has deliberated enough and "
        f"should move to {convene_destination}.\n"
        "- If no one has spoken yet, convene_panel must be false.\n"
        "- next_speaker must always be one of the listed council members.\n"
        "- Prefer speakers who add a distinct viewpoint, have not spoken recently, "
        "or can advance an unresolved tension.\n"
        "- Avoid calling the same speaker twice in a row unless that is clearly "
        "the strongest way to move the panel forward.\n"
        "- Do not include a rationale, instruction, or any other hidden steering.\n\n"
        "Return ONLY valid JSON matching this schema exactly:\n"
        '{"next_speaker": "Socrates", "convene_panel": false}'
    )


DIRECTOR_RESPONSE_FORMAT: dict[str, Any] = strict_json_schema(
    "model_council_director",
    properties={
        "next_speaker": {"type": "string", "enum": COUNCIL_ROSTER},
        "convene_panel": {"type": "boolean"},
    },
    required=["next_speaker", "convene_panel"],
)


# ---------------------------------------------------------------------------
# Debater turn
# ---------------------------------------------------------------------------


def render_persona_header(member: dict[str, str]) -> str:
    """The per-member persona header that opens every member-facing prompt.

    Carries the member's distinct voice (name, deliberation style + its behavior
    guidance, and assigned POV) even though the underlying agent role is shared
    across all invocations. Shared by the debate, independent and vote prompts so
    the persona framing — including the style-behavior line — stays identical.
    """
    style_guidance = DELIBERATION_STYLE_GUIDANCE[member["deliberation_style"]]
    return (
        f"YOU ARE {member['name']}.\n"
        f"YOUR DELIBERATION STYLE: {member['deliberation_style']}.\n"
        f"STYLE BEHAVIOR: {style_guidance}.\n"
        f"YOUR ASSIGNED PERSONALITY / POV: {member['pov']}\n"
    )


def _render_cast_list(cast: list[dict[str, str]]) -> str:
    return "\n".join(f"  - {member['name']} [{member['deliberation_style']}] — {member['pov']}" for member in cast)


def _render_transcript(turns: list[dict[str, Any]]) -> str:
    if not turns:
        return "(no one has spoken yet — you are opening the debate)"
    lines = []
    for turn in turns:
        style = f", {turn['deliberation_style']}" if turn.get("deliberation_style") else ""
        lines.append(f"[Round {turn['round']}] {turn['speaker']} ({turn['pov']}{style}):")
        lines.append(f"  {turn['argument']}")
    return "\n".join(lines)


def build_debater_user_prompt(
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    round_num: int,
    total_rounds: int,
    *,
    is_final: bool,
) -> str:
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
        "NEW CONTRIBUTIONS:\n"
        f"{_render_transcript(transcript) if transcript else '(none)'}\n\n"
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
# Independent turn
# ---------------------------------------------------------------------------


def build_independent_user_prompt(question: str) -> str:
    return (
        f"QUESTION:\n{question}\n\n"
        "You are analyzing this question INDEPENDENTLY. Other Council members "
        "are analyzing the very same question in parallel, but you will NOT see "
        "their answers and they will NOT see yours. After everyone finishes, a "
        "synthesizer reconciles all of the independent answers into one.\n\n"
        "RULES:\n"
        "- Give a single best, self-contained answer reasoned from your own "
        "perspective. It must stand on its own.\n"
        "- Ground factual claims with your read-only tools only when the "
        "question genuinely demands it — at most 1-2 calls.\n"
        "- Be substantive but tight: a short paragraph, not an essay.\n"
        "- Do NOT address other members or reference a debate — there is none "
        "to reference.\n\n"
        "Give your analysis now — no preamble, no name tag."
    )


# ---------------------------------------------------------------------------
# Synthesis
# ---------------------------------------------------------------------------


def build_synthesis_prompt(
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    judgment_type: list[str],
) -> str:
    if any(section in judgment_type for section in COURT_JUDGMENT_TYPES):
        requested_sections = "\n".join(
            f"  - {JUDGMENT_TYPE_LABELS[section]}" for section in COURT_JUDGMENT_TYPES if section in judgment_type
        )
        section_instructions = [
            "## Judgment\n"
            "- State the controlling outcome in 1-3 sentences.\n"
            "- Name the practical disposition: what should happen now.",
            "## Majority Opinion\n"
            "- Explain the controlling reasoning.\n"
            "- Name which justices join when the transcript supports it.",
        ]
        if "concurring_opinion" in judgment_type:
            section_instructions.append(
                "## Concurring Opinion\n"
                "- A concurrence agrees with the judgment but emphasizes different reasoning.\n"
                "- If unsupported, write one concise sentence saying no separate concurrence was filed."
            )
        if "dissenting_opinion" in judgment_type:
            section_instructions.append(
                "## Dissenting Opinion\n"
                "- A dissent disagrees with the judgment, the controlling reasoning, or both.\n"
                "- If unsupported, write one concise sentence saying no separate dissent was filed."
            )
        sections_text = "\n".join(section_instructions)
        return (
            "You are the Reporter of Decisions for the Model Council. Treat the "
            "council members as justices who have deliberated and now issue a "
            "written judgment. This is not a jury verdict; it is a reasoned "
            "court-style disposition.\n\n"
            f"QUESTION:\n{question}\n\n"
            "JUSTICES:\n"
            f"{_render_cast_list(cast)}\n\n"
            "FULL DELIBERATION TRANSCRIPT:\n"
            f"{_render_transcript(transcript)}\n\n"
            "REQUESTED OPINION SECTIONS:\n"
            f"{requested_sections}\n\n"
            "Write the judgment in Markdown with these sections, in this order:\n"
            f"{sections_text}\n\n"
            "Rules:\n"
            "- Do not invent vote counts; infer alignment from the transcript and "
            "say when alignment is ambiguous.\n"
            "- Keep the voice judicial but readable. No preamble before ## Judgment."
        )

    return (
        "You are the Chair of the Model Council. The Council has deliberated on this "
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


# ---------------------------------------------------------------------------
# Rapporteur
# ---------------------------------------------------------------------------


def build_rapporteur_prompt(
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
) -> str:
    """Build the Rapporteur prompt — a structured concordance over the members' statements.

    The Rapporteur reads the members' statements and emits a structured map of
    where they agree and diverge plus a single fused recommendation, rather than
    prose. The LLM returns strict JSON matching ``RAPPORTEUR_RESPONSE_FORMAT``:
    ``fused_answer`` and the five-array ``analysis`` object. The ``responses``
    array is NOT requested from the model — the orchestration layer attaches it
    deterministically from the transcript so each member's exact statement,
    persona, and model are preserved verbatim rather than re-summarized.
    """
    return (
        "You are the Rapporteur of the Model Council. The council members have each "
        "stated their findings on the question below. Your job is to reconcile their "
        "statements into a structured concordance — mapping precisely where they "
        "agree and where they diverge — and to produce a single fused recommendation. "
        "You do not add a new voice to the debate; you report on it.\n\n"
        f"QUESTION:\n{question}\n\n"
        "COUNCIL MEMBERS:\n"
        f"{_render_cast_list(cast)}\n\n"
        "MEMBER STATEMENTS:\n"
        f"{_render_transcript(transcript)}\n\n"
        "Produce TWO things:\n\n"
        "1. fused_answer — a single best reconciled recommendation in concise "
        "Markdown. Fuse the strongest, most-supported reasoning across the members "
        "into one direct answer the user can act on. Lead with the answer; keep it "
        "tight.\n\n"
        "2. analysis — a structured concordance with these five arrays, each a list "
        "of short strings:\n"
        "   - consensus: points most or all members agree on.\n"
        "   - contradictions: direct disagreements between specific members — name "
        "the members on each side of the disagreement.\n"
        "   - partial_coverage: points only some members addressed — coverage gaps "
        "across the answers (what some raised and others were silent on).\n"
        "   - unique_insights: distinct, valuable points raised by a single member — "
        "attribute each by member name.\n"
        "   - blind_spots: important considerations NO member raised — your own gap "
        "analysis of what the council collectively missed.\n\n"
        "Leave an array empty only when it genuinely has no entries. Keep each entry "
        "to one tight sentence. Return ONLY valid JSON matching the required schema."
    )


# Strict JSON schema for the Rapporteur structured call. ``responses`` is
# intentionally absent — the orchestration layer attaches it deterministically
# from the transcript rather than letting the model echo (and potentially
# mangle) each member's verbatim statement.
RAPPORTEUR_RESPONSE_FORMAT: dict[str, Any] = strict_json_schema(
    "model_council_rapporteur",
    properties={
        "fused_answer": {"type": "string", "minLength": 1},
        "analysis": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "consensus": {"type": "array", "items": {"type": "string"}},
                "contradictions": {"type": "array", "items": {"type": "string"}},
                "partial_coverage": {"type": "array", "items": {"type": "string"}},
                "unique_insights": {"type": "array", "items": {"type": "string"}},
                "blind_spots": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "consensus",
                "contradictions",
                "partial_coverage",
                "unique_insights",
                "blind_spots",
            ],
        },
    },
    required=["fused_answer", "analysis"],
)


# ---------------------------------------------------------------------------
# Vote
# ---------------------------------------------------------------------------


def render_ballot_question(question: str, ballot_type: str, options: list[str]) -> str:
    """The question the council deliberates and votes on, with its ballot type and exact option strings."""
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
    """One member's ballot prompt: a single option, or for ``multi_choice`` every option the member approves."""
    answer_shape = (
        "an array of one or more selected option strings"
        if ballot_type == "multi_choice"
        else "one selected option string"
    )
    return (
        f"{render_persona_header(member)}\n"
        "You have finished deliberating with the Model Council. Cast your final vote now.\n\n"
        f"{render_ballot_question(question, ballot_type, options)}\n\n"
        "COUNCIL MEMBERS:\n"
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
    """Strict JSON schema for one ballot, constrained to the exact option strings."""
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
        "model_council_vote",
        properties={"vote": vote_schema},
        required=["vote"],
    )
