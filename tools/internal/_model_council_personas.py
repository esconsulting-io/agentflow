"""
Model Council roster, model pool, POV archetypes, and status-line flavor copy.

Kept separate from ``model_council.py`` so the copy is easy to iterate on without
touching orchestration code. All lists are plain constants; the tool selects
randomly or deterministically as the debate progresses.
"""

from __future__ import annotations

COUNCIL_ROSTER: list[str] = [
    "Socrates",
    "Plato",
    "Aristotle",
    "Hypatia",
    "Pythagoras",
    "Euclid",
    "Fermat",
    "Ada Lovelace",
    "Galileo",
    "Copernicus",
    "Al-Khwarizmi",
    "Ibn Sina",
    "Emilie du Chatelet",
    "Mary Wollstonecraft",
    "Emmy Noether",
    "Alan Turing",
    "Rene Descartes",
    "David Hume",
    "Immanuel Kant",
    "Laozi",
    "Confucius",
    "Benjamin Banneker",
    "George Boole",
]

# Small multi-provider pool. IDs match ``framework/llm/model_registry.py``.
# The casting LLM picks one model per council member and prefers provider
# diversity where possible; max-size councils may still include two members
# on the same provider because the available provider set is smaller than the
# maximum council size.
MODEL_POOL: list[str] = [
    "anthropic/claude-opus-4-6",
    "openai/gpt-5.5",
    "xai/grok-4",
    "gemini/gemini-3.1-pro-preview",
    "anthropic/claude-sonnet-4-5-20250929",
]

# Synthesizer model cascade — tried in order, falling through to the next on
# failure (billing, rate limit, provider outage). Keeps the tool usable when
# any one provider is down. The Chair voice is still consistent within a
# single run; the fallback only kicks in if the primary is unreachable.
SYNTHESIZER_MODELS: list[str] = [
    "anthropic/claude-opus-4-6",
    "openai/gpt-5.5",
    "gemini/gemini-3.1-pro-preview",
]

# Casting model cascade — same fallback behavior. The casting call is short
# and structured-JSON-only, so any capable model works. We keep a cheap
# primary and fall back to heavier alternatives.
CASTING_MODELS: list[str] = [
    "anthropic/claude-sonnet-4-5-20250929",
    "openai/gpt-5.4-mini",
    "gemini/gemini-3.5-flash-lite",
]

# POV examples shown to the casting LLM — it picks or invents a POV/personality
# per council member based on the question. Not enforced as an enum.
POV_EXAMPLES: list[str] = [
    "risk-first — surfaces what could go wrong",
    "first-principles — strips the question to fundamentals",
    "pragmatist — what actually ships this quarter",
    "contrarian — argues the unpopular take",
    "user-empathy — what the end user actually feels",
    "data-driven — what the evidence supports",
    "long-horizon — optimizes for 3-year outcomes",
    "cost-aware — treats every decision as a budget trade",
]

# Debate behaviors the casting LLM may assign to individual council members.
# The tool caller also picks one of these as the council-level center of gravity;
# the caster then chooses per-member styles from the same bounded list.
DELIBERATION_STYLES: list[str] = [
    "balanced",
    "adversarial",
    "skeptical",
    "grounded",
    "contemplative",
    "methodical",
    "pragmatic",
    "creative",
]

DELIBERATION_STYLE_GUIDANCE: dict[str, str] = {
    "balanced": "blend support, critique, evidence, and practical judgment without over-weighting one posture",
    "adversarial": "actively argue against weak claims, stress-test assumptions, and surface failure modes",
    "skeptical": "withhold easy agreement, probe uncertainty, and ask what evidence would change the answer",
    "grounded": "decompose the question into fundamentals and rebuild the answer from core constraints",
    "contemplative": "sit with the topic, reason patiently through implications, and favor depth over speed",
    "methodical": (
        "explore multiple angles and alternate possibilities, check assumptions, and close loops before committing"
    ),
    "pragmatic": "favor implementable, near-term choices and operational tradeoffs",
    "creative": "generate non-obvious alternatives, reframes, and surprising combinations",
}

# Final answer shapes. ``consolidated_recommendation`` is the default and is
# mutually exclusive with the court-style opinion sections.
JUDGMENT_TYPES: list[str] = [
    "consolidated_recommendation",
    "majority_opinion",
    "concurring_opinion",
    "dissenting_opinion",
    "rapporteur",
]

COURT_JUDGMENT_TYPES: list[str] = [
    "majority_opinion",
    "concurring_opinion",
    "dissenting_opinion",
]

JUDGMENT_TYPE_LABELS: dict[str, str] = {
    "consolidated_recommendation": "Consolidated Recommendation",
    "majority_opinion": "Majority Opinion",
    "concurring_opinion": "Concurring Opinion",
    "dissenting_opinion": "Dissenting Opinion",
    "rapporteur": "Rapporteur",
}

# ---------------------------------------------------------------------------
# Lifecycle copy. These are the artifact-side panel-header strings written at
# specific phase transitions.
# ---------------------------------------------------------------------------

# Rendered when every model in a council member's fallback chain has failed —
# their argument text in the transcript uses one of these lines instead of a
# bland error message. ``{name}`` is substituted at format time.
COUNCIL_ABSENT_LINES: list[str] = [
    "{name} vanished into a footnote and missed the bell.",
    "{name} is still wrestling a chalkboard full of symbols.",
    "{name}'s abacus demanded a recess; their voice waits for the next round.",
    "{name} disappeared into the margin of a proof.",
    "A cloud of chalk dust briefly swallowed {name}'s conclusion.",
    "{name} is consulting an aggressively annotated scroll.",
    "{name} got trapped between premise two and premise three.",
    "{name} is still arguing with the symposium in their head.",
]

CAST_ASSEMBLED_TEMPLATE: str = "The chalk-dusted Council takes the stage: {names}"
CASTING_STATUS: str = "Casting the Council..."
ROUND_OPENING_STATUS: str = "Opening gambits are leaving chalk marks..."
ROUND_MIDDLE_STATUS: str = "The symposium is wobbling gloriously..."
ROUND_FINAL_STATUS: str = "The last theorem is sharpening..."
COUNCIL_MEMBER_SPEAKING_TEMPLATE: str = "{name} approaches the lectern..."
INDEPENDENT_ANALYSIS_STATUS: str = "The Council scatters to separate studies..."
INDEPENDENT_MEMBER_DONE_TEMPLATE: str = "{name} emerges with a finished page."
SYNTHESIS_STATUS: str = "Distilling the symposium..."
COURT_SYNTHESIS_STATUS: str = "Drafting the judgment..."
RAPPORTEUR_SYNTHESIS_STATUS: str = "The Rapporteur reconciles the independent findings..."
COMPLETE_STATUS: str = "The Council has delivered its recommendation."
COURT_COMPLETE_STATUS: str = "The Council has entered judgment."
RAPPORTEUR_COMPLETE_STATUS: str = "The Rapporteur files the concordance."
COUNCIL_DEGRADED_STATUS: str = "The hall stayed empty — no member could take the floor."
COUNCIL_ERROR_STATUS: str = "The Council drops its chalk and adjourns."
COUNCIL_CANCELLED_STATUS: str = "The Council stands down."

# Honest synthesis text returned when every council member failed to speak. No
# synthesizer LLM is invoked in this case; surfacing a fabricated recommendation
# over an empty room would be dishonest.
COUNCIL_DEGRADED_SYNTHESIS: str = (
    "The Council could not convene — every member was unavailable. No recommendation was produced."
)
