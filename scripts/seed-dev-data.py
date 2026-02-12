#!/usr/bin/env python3
"""
Seed development database with sample data.

This script creates sample agents, conversations, and messages for local development
and testing purposes.

Note: Default agent IDs are defined in migration 002_seed_default_agents.py
This script creates additional test data (conversations, messages).
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

# Default agent IDs from migration 002_seed_default_agents
# These agents are created by the migration, we just reference them here
DEFAULT_AGENT_IDS = {
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "MeetingsAgent": "038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    "SalesforceAgent": "7fa82919-7a1f-4a8e-ab07-7ab97498d2ed",
    "WordOfTheDayAgent": "d7908fea-8020-4832-be39-7e329947662e",
}


async def seed_database():
    """Seed the database with development data."""
    try:
        from framework.database.base import ConversationData, ConversationPartData
        from framework.database.connection import get_database

        print("=" * 70)
        print("AgentFlow Development Data Seeder")
        print("=" * 70)
        print()

        # Check if DATABASE_URL is set
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            print("❌ DATABASE_URL not set")
            print("   Set DATABASE_URL to use database seeding")
            print("   Example: export DATABASE_URL='postgresql://postgres:postgres@localhost:5432/agentflow'")
            return 1

        print("✓ DATABASE_URL is set")
        print(f"  Connection: {database_url.split('@')[-1] if '@' in database_url else 'local'}")
        print()

        # Get database connection
        db = await get_database()
        if db is None:
            print("❌ Could not connect to database")
            return 1

        print("✓ Connected to database")
        print()

        # Note: Default agents are created by migration 002_seed_default_agents
        # We just verify they exist and use their IDs for conversations
        print("Verifying default agents from migration 002...")

        # Load existing agents from database (created by migration)
        existing_agents = await db.list_agents()
        agent_map = {agent.name: agent for agent in existing_agents}

        print(f"  Found {len(existing_agents)} agents in database:")
        for agent in existing_agents:
            print(f"    - {agent.name} ({agent.agent_id})")

        # Use default agents for conversation creation
        created_agents = existing_agents[:3] if len(existing_agents) >= 3 else existing_agents

        print()

        now = datetime.now(timezone.utc).replace(tzinfo=None)

        # Seed conversations
        print("Creating sample conversations...")

        sample_conversations = []
        for i, agent in enumerate(created_agents[:2]):  # Create conversations for first 2 agents
            for j in range(2):  # 2 conversations per agent
                conv_data = ConversationData(
                    conversation_id=str(uuid4()),
                    title=f"Sample Conversation {i+1}-{j+1}",
                    agent_id=agent.agent_id,
                    created_at=now - timedelta(days=i + j),
                    updated_at=now - timedelta(hours=i + j),
                    is_active=True,
                )
                try:
                    await db.create_conversation(conv_data)
                    sample_conversations.append(conv_data)
                    print(f"  ✓ Created conversation: {conv_data.title} ({conv_data.conversation_id})")
                except Exception as e:
                    print(f"  ⚠ Conversation may already exist: {e}")

        print()

        # Seed conversation_parts
        print("Creating sample conversation parts...")

        for conv in sample_conversations:
            call_id_1 = f"call_seed_{uuid4().hex[:12]}"
            call_id_2 = f"call_seed_{uuid4().hex[:12]}"
            parts = [
                ConversationPartData(
                    part_id=f"seed_user_{uuid4().hex[:12]}",
                    conversation_id=conv.conversation_id,
                    part_type="user",
                    seq=0,
                    content="Hello! Can you help me with a task?",
                    started_at=conv.created_at,
                ),
                ConversationPartData(
                    part_id=f"seed_agent_{uuid4().hex[:12]}",
                    conversation_id=conv.conversation_id,
                    part_type="agent",
                    seq=1,
                    call_id=call_id_1,
                    root_call_id=call_id_1,
                    content="Of course! I'd be happy to help. What would you like assistance with?",
                    started_at=conv.created_at + timedelta(seconds=2),
                ),
                ConversationPartData(
                    part_id=f"seed_user_{uuid4().hex[:12]}",
                    conversation_id=conv.conversation_id,
                    part_type="user",
                    seq=2,
                    content="I need to analyze some data.",
                    started_at=conv.created_at + timedelta(seconds=5),
                ),
                ConversationPartData(
                    part_id=f"seed_agent_{uuid4().hex[:12]}",
                    conversation_id=conv.conversation_id,
                    part_type="agent",
                    seq=3,
                    call_id=call_id_2,
                    root_call_id=call_id_2,
                    content="I can help you with data analysis. What type of data are you working with?",
                    started_at=conv.created_at + timedelta(seconds=7),
                ),
            ]

            for p in parts:
                try:
                    await db.create_conversation_part(p)
                    print(f"  ✓ Created part (seq={p.seq}, type={p.part_type}) in {conv.title}")
                except Exception as e:
                    print(f"  ⚠ Part may already exist: {e}")

        print()
        print("=" * 70)
        print("✅ Database seeding completed!")
        print("=" * 70)
        print()
        print("Sample data created:")
        print(f"  - {len(created_agents)} agents")
        print(f"  - {len(sample_conversations)} conversations")
        print(f"  - {len(sample_conversations) * 4} conversation parts")
        print()
        print("You can now:")
        print("  - Start the application: python -m uvicorn main:app --reload")
        print("  - View agents: curl http://localhost:8000/agents")
        print("  - Access database: make db-shell-local")
        print()

        return 0

    except Exception as e:
        print(f"❌ Error seeding database: {e}")
        import traceback

        traceback.print_exc()
        return 1


if __name__ == "__main__":
    exit_code = asyncio.run(seed_database())
    sys.exit(exit_code)
