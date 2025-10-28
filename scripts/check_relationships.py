#!/usr/bin/env python3
"""Check agent relationships in database."""
import asyncio
import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from framework.database.connection import get_database
from sqlalchemy import text


async def check_relationships():
    """Check agent relationships in database."""
    db = await get_database()
    
    # List all agents
    agents = await db.list_agents(limit=100)
    print(f'Found {len(agents)} agents:')
    agent_map = {}
    for agent in agents:
        agent_id_short = agent.agent_id[:8]
        agent_map[agent.agent_id] = agent.name
        print(f'  - {agent.name:20s} (ID: {agent_id_short}..., Type: {agent.agent_type if hasattr(agent, "agent_type") else "N/A"})')
    
    # Check agent_relationships table
    print(f'\nChecking agent_relationships table...')
    try:
        # Use the raw connection from the db object
        async with db.async_session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    text('SELECT parent_id, child_id, relationship_type FROM agent_relationships')
                )
                relationships = result.fetchall()
                
                if len(relationships) == 0:
                    print('  ⚠️  NO RELATIONSHIPS FOUND!')
                    print('\n  This is the problem - sub-agents are not linked to MainAgent in the database.')
                    print('  The migration may not have run correctly.')
                else:
                    print(f'Found {len(relationships)} relationships:')
                    for row in relationships:
                        parent_name = agent_map.get(row[0], 'Unknown')
                        child_name = agent_map.get(row[1], 'Unknown')
                        print(f'  - {parent_name:15s} -> {child_name:15s} ({row[2]})')
    except Exception as e:
        print(f'  Error querying relationships: {e}')
    
    await db.close()


if __name__ == '__main__':
    asyncio.run(check_relationships())

