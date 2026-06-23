"""
Byte-for-byte prompt snapshot tests.

These lock the rendered system prompt every agent hands to the LLM. The
resolution mirrors ``PromptMixin.system_prompt`` at runtime: when the agent's
``@agent`` / ``@sub_agent`` decorator pre-resolved a ``system_prompt`` (e.g.
via ``role=`` / ``blocks=`` overrides), the fixture locks that decorator
output; otherwise it locks the ``build_prompt(agent_name=...)`` fallback. The
prompt that goes to the LLM must stay byte-identical across refactors so
provider prompt caches (Anthropic cache_control, OpenAI prefix cache) do not
invalidate on deploy and no semantic drift creeps in unnoticed.

If the rendered prompt legitimately changes, re-capture the fixture with
``scripts/capture_prompt_snapshots.py``. Regenerating must be a deliberate act.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agents import register_agent_implementations
from config.settings import SUB_AGENT_NAMES
from framework.agents.agent_factory import AgentFactory
from framework.prompts import build_prompt

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "rendered_prompts"
_AGENT_NAMES = sorted(p.stem for p in _FIXTURES_DIR.glob("*.txt"))


def _resolve_system_prompt(agent_name: str) -> str:
    """Mirror ``PromptMixin.system_prompt``'s decorator-aware resolution."""
    impl = AgentFactory.list_implementations().get(agent_name)
    config = getattr(impl, "_agent_config", None) if impl is not None else None
    decorated = getattr(config, "system_prompt", None)
    if isinstance(decorated, str) and decorated:
        return decorated
    return build_prompt(agent_name=agent_name).prompt


@pytest.fixture(scope="module", autouse=True)
def _ensure_agents_registered() -> None:
    register_agent_implementations()


@pytest.mark.parametrize("agent_name", _AGENT_NAMES)
def test_rendered_prompt_matches_fixture(agent_name: str) -> None:
    """The rendered system prompt must match the captured fixture exactly."""
    fixture = _FIXTURES_DIR / f"{agent_name}.txt"
    assert fixture.exists(), (
        f"Missing snapshot fixture: {fixture}. Re-run the snapshot capture "
        f"script if this agent was added intentionally."
    )

    expected = fixture.read_text()
    actual = _resolve_system_prompt(agent_name)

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


def test_background_dispatchable_sub_agents_have_prompt_snapshots() -> None:
    missing = sorted(set(SUB_AGENT_NAMES) - set(_AGENT_NAMES))
    assert not missing, f"Missing rendered prompt fixture(s): {', '.join(missing)}"
