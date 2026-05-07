"""
Jedi Council roster, model pool, POV archetypes, and status-line flavor copy.

Kept separate from ``jedi_council.py`` so the copy is easy to iterate on without
touching orchestration code. All lists are plain constants; the tool selects
randomly or deterministically as the debate progresses.
"""

from __future__ import annotations

JEDI_ROSTER: list[str] = [
    "Master Yoda",
    "Master Windu",
    "Master Kenobi",
    "Master Ahsoka Tano",
    "Master Luminara",
    "Master Plo Koon",
    "Master Rey",
    "Master Qui-Gon",
]

# One model per provider so a 3-member council always draws from three
# distinct reasoning lineages. IDs match ``framework/llm/model_registry.py``.
# The casting LLM is asked to pick one model per Jedi from this pool and to
# prefer provider diversity where possible.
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
    "gemini/gemini-2.5-flash",
]

# POV examples shown to the casting LLM — it picks or invents a POV per Jedi
# based on the question. Not enforced as an enum.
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

# ---------------------------------------------------------------------------
# Status-line flavor pools — rendered in the inline card and panel header.
# ---------------------------------------------------------------------------

CASTING_STATUS_LINES: list[str] = [
    "Firing up the midichlorians...",
    "Consulting the Force...",
    "Reading the Jedi Archives...",
    "Lighting the sabers...",
    "Summoning the Council...",
    "The holocron spins...",
    "The Temple doors open...",
    "A tremor in the Force, you sense...",
]

ROUND_OPENING_STATUS_LINES: list[str] = [
    "Opening arguments...",
    "The deliberation begins...",
    "First voices rise...",
    "Young Padawans take notes...",
    "The Council clears its throat...",
]

ROUND_MIDDLE_STATUS_LINES: list[str] = [
    "Rebuttal...",
    "The sabers clash (gently)...",
    "Arguments sharpen...",
    "Master Windu raises an eyebrow...",
    "Disagreement, the Council voices...",
    "The air grows thick with debate...",
]

ROUND_FINAL_STATUS_LINES: list[str] = [
    "Final deliberations...",
    "Last words spoken...",
    "The Council nears consensus...",
    "Kenobi makes his closing point...",
    "The Force guides their final words...",
]

# Rendered with ``{name}`` placeholder — the tool formats per Jedi.
JEDI_SPEAKING_STATUS_LINES: list[str] = [
    "{name} speaks...",
    "{name} meditates on the question...",
    "{name} consults the Force...",
    "{name} draws breath...",
    "{name} weighs their words...",
]

SYNTHESIS_STATUS_LINES: list[str] = [
    "The Force converges...",
    "The Council aligns...",
    "A verdict takes shape...",
    "Balance, we seek...",
    "The Chair weighs every argument...",
    "Wisdom distills...",
]

# Rendered when every model in a Jedi's fallback chain has failed — their
# argument text in the transcript uses one of these lines instead of a bland
# error message. ``{name}`` is substituted at format time.
JEDI_ABSENT_LINES: list[str] = [
    "{name} sensed a disturbance and held their counsel.",
    "{name}'s holocron dimmed; their voice was not heard this round.",
    "The Force eluded {name} this round.",
    "{name} meditated in silence, their counsel withheld.",
    "A great silence fell upon {name}.",
    "{name}'s lightsaber would not ignite; they held their tongue.",
    "{name} was too deep in the Force to return a word.",
    "Even Masters tire — {name} rested this round.",
    "{name}'s midichlorians faltered; the Council proceeds without their voice.",
]

CAST_ASSEMBLED_TEMPLATE: str = "The Council is seated: {names}"
COMPLETE_STATUS: str = "The Council has spoken."


def round_status_pool(round_num: int, total_rounds: int) -> list[str]:
    """Pick the flavor pool appropriate for ``round_num`` of ``total_rounds``.

    The final-round check wins for ``rounds=1`` (where the only round is also
    the closing one) so a single-round debate gets a closing-flavored status
    line rather than an opening one.
    """
    if round_num == total_rounds:
        return ROUND_FINAL_STATUS_LINES
    if round_num == 1:
        return ROUND_OPENING_STATUS_LINES
    return ROUND_MIDDLE_STATUS_LINES
