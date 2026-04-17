"""
Inspect an agent's content catalog — prompt blocks, artifacts, and skills
targeted at the named agent.

Usage::

    python -m scripts.inspect_agent MainAgent
    python scripts/inspect_agent.py MainAgent
    python scripts/inspect_agent.py MainAgent --json

Prints a human-readable table by default. Pass ``--json`` for the same
data structure returned by the ``/agents/<name>/manifest`` HTTP endpoint.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

# Allow ``python scripts/inspect_agent.py`` without needing ``-m``.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _print_section(title: str, rows: list[tuple[str, ...]], headers: tuple[str, ...]) -> None:
    print(f"\n{title}")
    print("─" * len(title))
    if not rows:
        print("  (none)")
        return
    # Compute column widths
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(str(cell))) for w, cell in zip(widths, row, strict=True)]
    fmt = "  " + "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print("  " + "  ".join("─" * w for w in widths))
    for row in rows:
        print(fmt.format(*(str(cell) for cell in row)))


def _gather(agent_name: str) -> dict:
    """Mirror of the ``/agents/<name>/manifest`` handler — keeps output identical."""
    from app.endpoints.manifests import artifacts_for, prompts_for, skills_for

    return {
        "agent": agent_name,
        "prompts": prompts_for(agent_name),
        "artifacts": artifacts_for(agent_name),
        "skills": skills_for(agent_name),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect an agent's content catalog.")
    parser.add_argument("agent", help="Agent name, e.g. MainAgent")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a human-readable table")
    args = parser.parse_args()

    # Trigger all three content discoveries: prompts + artifacts (via import
    # side effect) and skills (explicit scan, same as core/startup.py).
    import framework.prompts  # noqa: F401
    from framework.skills import global_skill_registry

    skill_dirs = [Path(__file__).resolve().parent.parent / "skills"]
    try:
        from framework.content_paths import customer_skill_roots

        skill_dirs.extend(customer_skill_roots())
    except ImportError:
        pass
    global_skill_registry.discover(skill_dirs)

    data = _gather(args.agent)

    if args.json:
        print(json.dumps(data, indent=2))
        return 0

    print(f"Agent: {data['agent']}")

    static = data["prompts"]["static"]
    _print_section(
        f"Prompts — static ({len(static)})",
        [(b["order"] or "-", b["name"], b["category"], b.get("description") or "") for b in static],
        headers=("order", "name", "category", "description"),
    )

    dynamic = data["prompts"]["dynamic"]
    _print_section(
        f"Prompts — dynamic ({len(dynamic)})",
        [(b["name"], b["category"], str(b["ttl"] or "-"), b.get("description") or "") for b in dynamic],
        headers=("name", "category", "ttl", "description"),
    )

    artifacts = data["artifacts"]
    _print_section(
        f"Artifacts ({len(artifacts)})",
        [(a["type"], a["label"], a["icon"], ",".join(a["actions"]) or "-", a["display_mode"]) for a in artifacts],
        headers=("type", "label", "icon", "actions", "display"),
    )

    skills = data["skills"]
    _print_section(
        f"Skills ({len(skills)})",
        [(s["name"], (s["description"] or "")[:80]) for s in skills],
        headers=("name", "description"),
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
