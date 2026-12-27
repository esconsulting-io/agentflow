"""
Model Council roster, POV archetypes, and status-line flavor copy.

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
    "vote",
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

ASSEMBLED_STATUS: str = "Assembled"
CASTING_STATUS: str = "Assembling"
ROUND_OPENING_STATUS: str = "Discussing"
ROUND_MIDDLE_STATUS: str = "Debating"
ROUND_FINAL_STATUS: str = "Concluding"
COUNCIL_MEMBER_SPEAKING_TEMPLATE: str = "{name} speaking"
INDEPENDENT_ANALYSIS_STATUS: str = "Analyzing"
INDEPENDENT_MEMBER_DONE_TEMPLATE: str = "{name} finished"
SYNTHESIS_STATUS: str = "Summarizing"
COURT_SYNTHESIS_STATUS: str = "Deliberating"
RAPPORTEUR_SYNTHESIS_STATUS: str = "Summarizing"
COMPLETE_STATUS: str = "Ready"
COURT_COMPLETE_STATUS: str = "Ready"
RAPPORTEUR_COMPLETE_STATUS: str = "Ready"
VOTING_STATUS: str = "Voting"
VOTE_COMPLETE_STATUS: str = "Ready"
COUNCIL_DEGRADED_STATUS: str = "Unavailable"
COUNCIL_ERROR_STATUS: str = "Failed"
COUNCIL_CANCELLED_STATUS: str = "Cancelled"

# Honest synthesis text returned when every council member failed to speak. No
# synthesizer LLM is invoked in this case; surfacing a fabricated recommendation
# over an empty room would be dishonest.
COUNCIL_DEGRADED_SYNTHESIS: str = (
    "The Council could not convene — every member was unavailable. No recommendation was produced."
)
