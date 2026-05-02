"""Regenerate the rendered-prompt snapshot fixtures.

The snapshots in ``tests/fixtures/rendered_prompts/<AgentName>.txt`` lock the
byte-for-byte output of ``build_prompt`` so a refactor can't silently drift
the prompt that goes to the LLM (and invalidate prefix caches at deploy
time). Regenerating must be a deliberate act — only run this after you've
confirmed the prompt change is intended.

Usage:
    uv run python -m scripts.capture_prompt_snapshots

The script walks the existing fixture filenames; it only rewrites snapshots
that already exist. To add a new agent's snapshot, drop an empty
``<AgentName>.txt`` next to the others and re-run.
"""

from __future__ import annotations

from pathlib import Path

from framework.prompts import build_prompt

_FIXTURES_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "rendered_prompts"


def main() -> None:
    if not _FIXTURES_DIR.is_dir():
        raise SystemExit(f"Fixtures directory not found: {_FIXTURES_DIR}")

    fixtures = sorted(_FIXTURES_DIR.glob("*.txt"))
    if not fixtures:
        raise SystemExit(f"No snapshot fixtures found in {_FIXTURES_DIR}")

    for fixture in fixtures:
        agent_name = fixture.stem
        rendered = build_prompt(agent_name=agent_name).prompt
        fixture.write_text(rendered)
        print(f"  regenerated {fixture.name}: {len(rendered)} bytes")

    print(f"done — {len(fixtures)} fixture(s) updated")


if __name__ == "__main__":
    main()
