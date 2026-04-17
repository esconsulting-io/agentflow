"""
Byte-for-byte prompt snapshot tests.

These guard the incremental refactor from content-primitives Phase 1 through
Phase 2. Phase 1 was internal-only; Phase 2 swapped the inclusion mechanism
(AGENT_BLOCKS literal → registry-derived) and reorganizes files. The rendered
system prompt for every seeded agent must stay byte-identical across both,
so LLM provider prompt caches (Anthropic cache_control, OpenAI prefix cache)
do not invalidate on deploy and no semantic drift creeps in unnoticed.

If the rendered prompt legitimately changes, re-capture the fixture with the
helper in ``scripts/capture_prompt_snapshots.py`` (or any equivalent script
that calls ``build_prompt``). Regenerating must be a deliberate act.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from framework.prompts import build_prompt

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "rendered_prompts"
_AGENT_NAMES = sorted(p.stem for p in _FIXTURES_DIR.glob("*.txt"))


@pytest.mark.parametrize("agent_name", _AGENT_NAMES)
def test_rendered_prompt_matches_fixture(agent_name: str) -> None:
    """The rendered system prompt must match the captured fixture exactly."""
    fixture = _FIXTURES_DIR / f"{agent_name}.txt"
    assert fixture.exists(), (
        f"Missing snapshot fixture: {fixture}. Re-run the snapshot capture "
        f"script if this agent was added intentionally."
    )

    expected = fixture.read_text()
    actual = build_prompt(agent_name=agent_name).prompt

    if actual != expected:
        # Show a short diff preview so CI failures are actionable.
        diff_point = next(
            (i for i, (a, b) in enumerate(zip(actual, expected, strict=False)) if a != b),
            min(len(actual), len(expected)),
        )
        preview_start = max(0, diff_point - 80)
        preview_end = diff_point + 80
        pytest.fail(
            f"Rendered prompt for {agent_name!r} diverged from fixture at byte {diff_point}.\n"
            f"  expected length: {len(expected)}  actual length: {len(actual)}\n"
            f"  expected near diff: {expected[preview_start:preview_end]!r}\n"
            f"  actual near diff:   {actual[preview_start:preview_end]!r}\n"
        )
