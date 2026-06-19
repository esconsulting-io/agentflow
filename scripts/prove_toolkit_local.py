#!/usr/bin/env python3
"""Prove a local ToolKit tool is visible and executable through MainAgent.

This intentionally uses the current in-process registration path:
agent implementation import, normal tool discovery, ToolKit discovery, then
MainAgent tool execution. It does not require a new endpoint or DB schema.

Usage:
    uv run python scripts/prove_toolkit_local.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _load_runtime() -> list[str]:
    from agents import register_agent_implementations
    from framework.toolkits.discovery import import_toolkit_modules
    from framework.tools.discovery import import_internal_capability_modules, import_tool_modules

    register_agent_implementations()
    import_internal_capability_modules()
    import_tool_modules("tools")
    toolkit_discovery = import_toolkit_modules(raise_on_failure=False)
    toolkit_discovery.raise_for_failures()
    return toolkit_discovery.loaded_modules


def _build_agent(agent_name: str):
    from agents import register_agent_implementations
    from framework.agents.agent_factory import AgentFactory

    register_agent_implementations()
    agent_cls = AgentFactory.list_implementations().get(agent_name)
    if agent_cls is None:
        raise RuntimeError(f"Agent {agent_name!r} is not registered")
    return agent_cls()


async def _run_tool(tool: Any, *, message: str, uppercase: bool) -> dict[str, Any]:
    from framework.models.executable import EventType

    events = [
        event
        async for event in tool.run(
            input={"message": message, "uppercase": uppercase},
            stream=False,
            verbose=False,
        )
    ]
    errors = [event for event in events if event.type == EventType.ERROR]
    if errors:
        raise RuntimeError(f"Tool emitted error: {errors[-1].content}")

    for event in reversed(events):
        if event.type == EventType.END and isinstance(event.content, dict):
            result = event.content.get("result")
            if isinstance(result, dict):
                return result
            raise RuntimeError(f"Tool END event did not contain a dict result: {event.content}")
    raise RuntimeError("Tool did not emit an END event")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", default="MainAgent", help="Agent name to inspect")
    parser.add_argument("--tool", default="syncly_toolkit_ping", help="ToolKit tool name to execute")
    parser.add_argument("--message", default="hello from syncly toolkit", help="Message passed to the proof tool")
    parser.add_argument("--uppercase", action="store_true", help="Uppercase the message in the proof tool")
    args = parser.parse_args()

    loaded_toolkit_modules = _load_runtime()
    agent = _build_agent(args.agent)
    tool_names = set(agent.list_tools())
    if args.tool not in tool_names:
        raise RuntimeError(f"Tool {args.tool!r} was not visible to {args.agent}. Available tools: {sorted(tool_names)}")

    tool = agent.tool_manager.get_tool(args.tool)
    if tool is None:
        raise RuntimeError(f"Tool {args.tool!r} was listed but could not be loaded from the tool manager")

    result = await _run_tool(tool, message=args.message, uppercase=args.uppercase)
    proof = {
        "agent": agent.name,
        "tool": tool.name,
        "tool_visible": True,
        "loaded_toolkit_modules": loaded_toolkit_modules,
        "input_schema": tool.to_dict().get("parameters"),
        "result": result,
    }
    print(json.dumps(proof, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
