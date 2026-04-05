#!/usr/bin/env python3
"""Print OpenAI tool schema for any registered tool. Run from agentflow directory."""

import argparse
import asyncio
import json
import sys

# Ensure we can import from the project
sys.path.insert(0, ".")


async def main():
    parser = argparse.ArgumentParser(description="Print tool schema as seen by the model")
    parser.add_argument("tool_name", help="Name of the tool (e.g., update_meeting)")
    parser.add_argument("--agent", default="MeetingsAgent", help="Agent that owns the tool")
    args = parser.parse_args()

    # Import after path setup
    from framework.agents.agent_factory import AgentFactory

    # Get the agent
    agent = await AgentFactory.create_by_type(args.agent.lower().replace("agent", ""))
    if not agent:
        # Try direct class instantiation for sub-agents
        try:
            if args.agent == "MeetingsAgent":
                from agents.meetings_agent import MeetingsAgent

                agent = MeetingsAgent()
            elif args.agent == "EmailsAgent":
                from agents.emails_agent import EmailsAgent

                agent = EmailsAgent()
            elif args.agent == "TasksAgent":
                from agents.tasks_agent import TasksAgent

                agent = TasksAgent()
            else:
                print(f"Agent '{args.agent}' not found")
                sys.exit(1)
        except (ImportError, RuntimeError, ValueError) as e:
            print(f"Failed to load agent: {e}")
            sys.exit(1)

    # Find the tool
    tool = agent.tool_manager.get_tool(args.tool_name)
    if not tool:
        print(f"Tool '{args.tool_name}' not found. Available tools:")
        for name in sorted(agent.list_tools()):
            print(f"  - {name}")
        sys.exit(1)

    # Print what the model sees
    tool_def = tool.get_tool_definition()
    print(json.dumps(tool_def, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
