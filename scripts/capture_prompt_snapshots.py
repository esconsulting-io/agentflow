"""Regenerate the rendered-prompt snapshot fixtures.

The snapshots in ``tests/fixtures/rendered_prompts/<AgentName>.txt`` lock the
byte-for-byte output of the agent's resolved system prompt so a refactor
can't silently drift the prompt that goes to the LLM (and invalidate prefix
caches at deploy time). Regenerating must be a deliberate act — only run this
after you've confirmed the prompt change is intended.

The resolution mirrors ``PromptMixin.system_prompt`` at runtime:
- if the agent's ``@agent`` / ``@sub_agent`` decorator pre-resolved a
  ``system_prompt`` (e.g. via ``role=`` / ``blocks=`` overrides), use that —
  it's the byte-identical string the agent's ``self.config.system_prompt``
  hands to the LLM.
- otherwise (``MainAgent``, ``default``), call ``build_prompt(agent_name=...)``
  the same way the runtime falls back.

Usage:
    uv run python -m scripts.capture_prompt_snapshots

The script walks the existing fixture filenames; it only rewrites snapshots
that already exist. To add a new agent's snapshot, drop an empty
``<AgentName>.txt`` next to the others and re-run.
"""

from __future__ import annotations

from pathlib import Path

from framework.agents.agent_factory import AgentFactory
from framework.prompts import build_prompt

_FIXTURES_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "rendered_prompts"


def _resolve_system_prompt(agent_name: str) -> str:
    """Mirror ``PromptMixin.system_prompt``'s decorator-aware resolution."""
    impl = AgentFactory.list_implementations().get(agent_name)
    config = getattr(impl, "_agent_config", None) if impl is not None else None
    decorated = getattr(config, "system_prompt", None)
    if isinstance(decorated, str) and decorated:
        return decorated
    return build_prompt(agent_name=agent_name).prompt


def main() -> None:
    if not _FIXTURES_DIR.is_dir():
        raise SystemExit(f"Fixtures directory not found: {_FIXTURES_DIR}")

    fixtures = sorted(_FIXTURES_DIR.glob("*.txt"))
    if not fixtures:
        raise SystemExit(f"No snapshot fixtures found in {_FIXTURES_DIR}")

    # Ensure all decorated agents are registered so we can look up their
    # decorator-resolved system prompts.
    from agents import register_agent_implementations

    register_agent_implementations()

    for fixture in fixtures:
        agent_name = fixture.stem
        rendered = _resolve_system_prompt(agent_name)
        fixture.write_text(rendered)
        print(f"  regenerated {fixture.name}: {len(rendered)} bytes")

    print(f"done — {len(fixtures)} fixture(s) updated")


if __name__ == "__main__":
    main()
