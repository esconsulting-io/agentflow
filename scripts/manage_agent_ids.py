#!/usr/bin/env python3
"""
Agent ID Management Script

This script provides a CLI interface for managing persistent agent IDs.
"""

import argparse
import sys
from pathlib import Path

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from config.agent_persistence import (  # noqa: E402
    delete_agent_id,
    ensure_agent_id,
    get_agent_id,
    list_agent_ids,
    reset_to_defaults,
    set_agent_id,
)


def cmd_list(_args):
    """List all agent IDs."""
    agent_ids = list_agent_ids()

    if not agent_ids:
        print("No agent IDs configured.")
        return 0

    print("Configured Agent IDs:")
    print("-" * 60)
    for name, agent_id in sorted(agent_ids.items()):
        print(f"  {name:30s} -> {agent_id}")
    print("-" * 60)
    print(f"Total: {len(agent_ids)} agent(s)")

    return 0


def cmd_get(args):
    """Get the ID for a specific agent."""
    agent_name = args.name
    agent_id = get_agent_id(agent_name)

    if agent_id:
        print(f"Agent '{agent_name}' ID: {agent_id}")
        return 0
    else:
        print(f"Agent '{agent_name}' not found in configuration.")
        return 1


def cmd_set(args):
    """Set the ID for a specific agent."""
    agent_name = args.name
    agent_id = args.id

    success = set_agent_id(agent_name, agent_id)

    if success:
        print(f"✅ Set agent '{agent_name}' ID to: {agent_id}")
        return 0
    else:
        print(f"❌ Failed to set agent ID for '{agent_name}'")
        return 1


def cmd_ensure(args):
    """Ensure an agent has a persistent ID."""
    agent_name = args.name
    agent_id = ensure_agent_id(agent_name)

    print(f"Agent '{agent_name}' ID: {agent_id}")
    return 0


def cmd_delete(args):
    """Delete an agent ID."""
    agent_name = args.name

    success = delete_agent_id(agent_name)

    if success:
        print(f"✅ Deleted agent ID for '{agent_name}'")
        return 0
    else:
        print(f"Agent '{agent_name}' not found in configuration.")
        return 1


def cmd_reset(args):
    """Reset all agent IDs to defaults."""
    if not args.force:
        response = input("⚠️  This will reset all agent IDs to defaults. Continue? (y/N): ")
        if response.lower() != "y":
            print("Cancelled.")
            return 0

    success = reset_to_defaults()

    if success:
        print("✅ Reset agent IDs to defaults")
        return cmd_list(args)
    else:
        print("❌ Failed to reset agent IDs")
        return 1


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Manage persistent agent IDs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # List all agent IDs
  python scripts/manage_agent_ids.py list

  # Get ID for a specific agent
  python scripts/manage_agent_ids.py get MasterAgent

  # Set custom ID for an agent
  python scripts/manage_agent_ids.py set MasterAgent my-custom-id

  # Ensure an agent has a persistent ID
  python scripts/manage_agent_ids.py ensure MasterAgent

  # Delete an agent ID
  python scripts/manage_agent_ids.py delete MasterAgent

  # Reset to default IDs
  python scripts/manage_agent_ids.py reset --force
        """,
    )

    subparsers = parser.add_subparsers(dest="command", help="Command to execute")
    subparsers.required = True

    # List command
    parser_list = subparsers.add_parser("list", help="List all agent IDs")
    parser_list.set_defaults(func=cmd_list)

    # Get command
    parser_get = subparsers.add_parser("get", help="Get ID for a specific agent")
    parser_get.add_argument("name", help="Agent name")
    parser_get.set_defaults(func=cmd_get)

    # Set command
    parser_set = subparsers.add_parser("set", help="Set ID for a specific agent")
    parser_set.add_argument("name", help="Agent name")
    parser_set.add_argument("id", help="Agent ID to assign")
    parser_set.set_defaults(func=cmd_set)

    # Ensure command
    parser_ensure = subparsers.add_parser("ensure", help="Ensure an agent has a persistent ID")
    parser_ensure.add_argument("name", help="Agent name")
    parser_ensure.set_defaults(func=cmd_ensure)

    # Delete command
    parser_delete = subparsers.add_parser("delete", help="Delete an agent ID")
    parser_delete.add_argument("name", help="Agent name")
    parser_delete.set_defaults(func=cmd_delete)

    # Reset command
    parser_reset = subparsers.add_parser("reset", help="Reset all agent IDs to defaults")
    parser_reset.add_argument("--force", action="store_true", help="Skip confirmation prompt")
    parser_reset.set_defaults(func=cmd_reset)

    # Parse arguments
    args = parser.parse_args()

    # Execute command
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n\nInterrupted.")
        return 130
    except Exception as e:
        print(f"❌ Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
