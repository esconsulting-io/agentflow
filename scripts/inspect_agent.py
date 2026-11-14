"""
Inspect an agent's content catalog — prompt blocks, artifacts, skills,
tools, and sub-agents targeted at the named agent.

Usage::

    uv run python -m scripts.inspect_agent MainAgent
    uv run python scripts/inspect_agent.py MainAgent
    uv run python scripts/inspect_agent.py MainAgent --json

Prints a human-readable table by default. Pass ``--json`` for the same
data structure returned by the ``/api/v1/agents/<agent_id>/manifest`` HTTP endpoint for that agent.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

# Allow ``uv run python scripts/inspect_agent.py`` without needing ``-m``.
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


async def _gather(agent_name: str) -> dict:
    """Build the same shape as ``/api/v1/agents/<agent_id>/manifest`` for the named agent, with one
    deliberate divergence: when the agent has no ``_db_agent_id`` (e.g. a
    locally built agent that was never persisted), the HTTP handler returns
    404 while this script returns empty ``artifacts`` / ``skills`` lists so
    the remaining sections still render. Tools / sub-agents / prompts are
    DB-independent and match the endpoint verbatim.
    """
    from app.endpoints.manifests import artifacts, prompts, skills, sub_agents, tools
    from app.endpoints.shared import get_agent_registry
    from framework.database.connection import get_database

    agent = None
    try:
        registry = get_agent_registry()
        agent = await registry.get_agent_by_name(agent_name)
    except RuntimeError:
        pass

    if agent is None:
        from framework.agents.agent_factory import AgentFactory

        AgentFactory.ensure_implementations_registered()
        agent_cls = AgentFactory.list_implementations().get(agent_name)
        agent = agent_cls() if agent_cls else None
    if agent is None:
        raise SystemExit(f"Agent '{agent_name}' not found")
    agent_db_id = getattr(agent, "_db_agent_id", None)
    db = await get_database() if agent_db_id else None
    return {
        "agent": agent_name,
        "prompts": prompts(agent_name, role=getattr(agent, "role", None)),
        "artifacts": await artifacts(db, agent_db_id) if db and agent_db_id else [],
        "skills": await skills(db, agent_db_id) if db and agent_db_id else [],
        "tools": tools(agent),
        "sub_agents": sub_agents(agent),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect an agent's content catalog.")
    parser.add_argument("agent", help="Agent name, e.g. MainAgent")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a human-readable table")
    args = parser.parse_args()

    # Compose configured extensions, then trigger content + tool discovery so local inspection matches startup.
    from framework.extensions.loader import load_configured_extensions

    load_configured_extensions()

    import framework.prompts  # noqa: F401
    from framework.prompts.blocks import discover_extension_prompts
    import framework.skills  # noqa: F401

    discover_extension_prompts()
    from framework.toolkits.discovery import import_toolkit_modules
    from framework.tools.discovery import import_tool_modules

    import_tool_modules("tools")
    import_toolkit_modules()

    data = asyncio.run(_gather(args.agent))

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
        [
            (a["name"], a["id"], a["label"], a["icon"], ",".join(a["actions"]) or "-", a["display_mode"])
            for a in artifacts
        ],
        headers=("name", "id", "label", "icon", "actions", "display"),
    )

    skills = data["skills"]
    _print_section(
        f"Skills ({len(skills)})",
        [(s["name"], s["id"], (s["description"] or "")[:80]) for s in skills],
        headers=("name", "id", "description"),
    )

    tools = data["tools"]
    _print_section(
        f"Tools ({len(tools)})",
        [(t["name"], t["id"], (t.get("description") or "")[:80]) for t in tools],
        headers=("name", "id", "description"),
    )

    sub_agents = data["sub_agents"]
    _print_section(
        f"Sub-agents ({len(sub_agents)})",
        [(s["name"], s["id"] or "-", (s.get("description") or "")[:80]) for s in sub_agents],
        headers=("name", "id", "description"),
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
