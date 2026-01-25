#!/usr/bin/env python3
"""Check agent subagent relationships in database."""
import asyncio
import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from framework.database.connection import get_database
from sqlalchemy import text


async def check_relationships():
    """Check agent subagent relationships in database."""
    db = await get_database()
    
    # List all agents
    agents = await db.list_agents(limit=100)
    print(f'Found {len(agents)} agents:')
    agent_map = {}
    for agent in agents:
        agent_id_short = agent.agent_id[:8]
        agent_map[agent.agent_id] = agent.name
        impl_type = getattr(agent, 'implementation_type', 'unknown')
        print(f'  - {agent.name:20s} (ID: {agent_id_short}..., Type: {impl_type})')
    
    # Check agent_subagents table
    print(f'\nChecking agent_subagents table...')
    try:
        # Use the raw connection from the db object
        async with db.async_session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text('SELECT parent_id, child_id FROM agent_subagents')
                )
                relationships = result.fetchall()
                
                if len(relationships) == 0:
                    print('  ⚠️  NO SUBAGENT RELATIONSHIPS FOUND!')
                    print('\n  This is the problem - sub-agents are not linked to MainAgent in the database.')
                    print('  Run the seed scripts to populate relationships.')
                else:
                    print(f'Found {len(relationships)} subagent relationships:')
                    for row in relationships:
                        parent_name = agent_map.get(row[0], 'Unknown')
                        child_name = agent_map.get(row[1], 'Unknown')
                        print(f'  - {parent_name:15s} -> {child_name:15s}')
    except Exception as e:
        print(f'  Error querying subagent relationships: {e}')
    
    # Check agent_tools table
    print(f'\nChecking agent_tools table...')
    try:
        async with db.async_session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text('SELECT agent_id, tool_name, is_active FROM agent_tools ORDER BY agent_id')
                )
                tool_assignments = result.fetchall()
                
                if len(tool_assignments) == 0:
                    print('  ⚠️  NO TOOL ASSIGNMENTS FOUND!')
                    print('\n  Run seed_system_tools.py to populate tool assignments.')
                else:
                    print(f'Found {len(tool_assignments)} tool assignments:')
                    for row in tool_assignments:
                        agent_name = agent_map.get(row[0], row[0][:8])
                        active = '✓' if row[2] else '✗'
                        print(f'  - {agent_name:20s} <- {row[1]:30s} [{active}]')
    except Exception as e:
        print(f'  Error querying tool assignments: {e}')
    
    await db.close()


if __name__ == '__main__':
    asyncio.run(check_relationships())

