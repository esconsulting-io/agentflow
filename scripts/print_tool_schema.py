#!/usr/bin/env python3
"""Print OpenAI tool schema for any registered tool. Run from the repository root."""

import argparse
import json
import sys

# Ensure we can import from the project.
sys.path.insert(0, ".")


def main():
    parser = argparse.ArgumentParser(description="Print tool schema as seen by the model")
    parser.add_argument("tool_name", help="Name of the tool (e.g., update_meeting)")
    parser.add_argument("--agent", default="MainAgent", help="Agent that owns the tool")
    args = parser.parse_args()

    # Import after path setup
    from agents import register_agent_implementations
    from framework.agents.agent_factory import AgentFactory
    from framework.tools.discovery import ToolDiscoveryError, import_tool_modules

    register_agent_implementations()
    implementations = AgentFactory.list_implementations()
    if not implementations:
        print("No agent implementations are registered after register_agent_implementations().")
        sys.exit(1)
    if args.agent not in implementations:
        print(f"Agent '{args.agent}' not found. Available agents:")
        for name in sorted(implementations):
            print(f"  - {name}")
        sys.exit(1)

    try:
        import_tool_modules("tools")
    except ToolDiscoveryError as exc:
        print(f"Failed to import tool modules: {exc}", file=sys.stderr)
        sys.exit(1)
    from framework.registry import tool_registry

    # Find the tool
    tool = tool_registry.get_tool(args.tool_name)
    if not tool:
        print(f"Tool '{args.tool_name}' not found. Available tools:")
        for name in sorted(registered_tool.name for registered_tool in tool_registry.list_all_tools()):
            print(f"  - {name}")
        sys.exit(1)

    declared_targets = tool_registry.get_decorator_tool_target_agents(args.tool_name)
    if not declared_targets:
        # Tools without decorator-declared targets are global; there is no agent scope to validate.
        pass
    elif args.agent not in declared_targets:
        print(
            f"Tool '{args.tool_name}' is not declared for agent '{args.agent}'. "
            f"Declared agents: {', '.join(sorted(declared_targets))}"
        )
        sys.exit(1)

    # Print what the model sees
    tool_def = tool.get_tool_definition()
    print(json.dumps(tool_def, indent=2))


if __name__ == "__main__":
    main()
