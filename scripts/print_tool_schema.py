#!/usr/bin/env python3
"""Print OpenAI tool schema for any registered tool."""

import argparse
import json
from pathlib import Path
import sys
import traceback

# Ensure we can import from the project for invocations outside the repo root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _resolve_agent_name(agent_name: str) -> str | None:
    from framework.agents.agent_factory import AgentFactory

    implementations = AgentFactory.list_implementations()
    stripped = agent_name.strip()
    if stripped in implementations:
        return stripped

    requested_key = stripped.lower()
    case_insensitive_matches = [name for name in implementations if name.lower() == requested_key]
    if len(case_insensitive_matches) == 1:
        return case_insensitive_matches[0]
    if len(case_insensitive_matches) > 1:
        return None

    if not stripped.lower().endswith("agent"):
        shorthand_key = f"{stripped}Agent".lower()
        shorthand_matches = [name for name in implementations if name.lower() == shorthand_key]
        if len(shorthand_matches) == 1:
            return shorthand_matches[0]

    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Print tool schema as seen by the model")
    parser.add_argument("tool_name", help="Name of the tool (e.g., update_meeting)")
    parser.add_argument("--agent", help="Optional agent scope to validate")
    args = parser.parse_args()

    # Import after path setup.
    from agents import register_agent_implementations
    from framework.agents.agent_factory import AgentFactory
    from framework.toolkits.discovery import import_toolkit_modules
    from framework.tools.discovery import ToolDiscoveryError, import_tool_modules

    register_agent_implementations()
    implementations = AgentFactory.list_implementations()
    if not implementations:
        print("No agent implementations are registered after register_agent_implementations().")
        return 1

    try:
        import_tool_modules("tools")
    except ToolDiscoveryError as exc:
        print(f"Failed to import tool modules: {exc}", file=sys.stderr)
        return 1
    except ImportError as exc:
        print(f"Failed to import required module while discovering tools: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1

    try:
        import_toolkit_modules()
    except ToolDiscoveryError as exc:
        print(f"Failed to import toolkit modules: {exc}", file=sys.stderr)
        return 1
    except ImportError as exc:
        print(f"Failed to import required module while discovering toolkits: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1

    from framework.registry import tool_registry

    tool = tool_registry.get_tool(args.tool_name)
    if not tool:
        print(f"Tool '{args.tool_name}' not found. Available tools:")
        for name in sorted(registered_tool.name for registered_tool in tool_registry.list_all_tools()):
            print(f"  - {name}")
        return 1

    if args.agent:
        requested_agent_name = args.agent
        resolved_agent_name = _resolve_agent_name(requested_agent_name)
        if resolved_agent_name is None:
            print(f"Agent '{requested_agent_name}' not found. Available agents:")
            for name in sorted(implementations):
                print(f"  - {name}")
            return 1

        declared_targets = tool_registry.get_decorator_tool_target_agents(args.tool_name)
        if declared_targets and resolved_agent_name not in declared_targets:
            print(
                f"Tool '{args.tool_name}' is not declared for agent '{resolved_agent_name}'. "
                f"Declared agents: {', '.join(sorted(declared_targets))}"
            )
            return 1

    print(json.dumps(tool.get_tool_definition(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
