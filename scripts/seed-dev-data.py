#!/usr/bin/env python3
"""
Seed development database with sample data.

This script creates sample agents, conversations, and messages for local development
and testing purposes.
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


async def seed_database():
    """Seed the database with development data."""
    try:
        from framework.database.connection import get_database
        from framework.database.base import AgentData, ConversationData, MessageData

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

        print(f"✓ DATABASE_URL is set")
        print(f"  Connection: {database_url.split('@')[-1] if '@' in database_url else 'local'}")
        print()

        # Get database connection
        db = await get_database()
        if db is None:
            print("❌ Could not connect to database")
            return 1

        print("✓ Connected to database")
        print()

        # Seed agents
        print("Creating sample agents...")
        now = datetime.utcnow()

        sample_agents = [
            AgentData(
                agent_id=str(uuid4()),
                name="MasterAgent",
                description="Primary agent for coordinating tasks and delegating to sub-agents",
                icon="🤖",
                tool_count=15,
                sub_agent_count=3,
                system_prompt="You are a helpful AI assistant that coordinates with specialized sub-agents.",
                enable_planning=True,
                enable_reasoning=True,
                created_at=now,
                updated_at=now,
                is_active=True,
            ),
            AgentData(
                agent_id=str(uuid4()),
                name="SalesforceAgent",
                description="Specialized agent for Salesforce operations",
                icon="☁️",
                tool_count=8,
                sub_agent_count=0,
                system_prompt="You are a Salesforce expert that helps users interact with their Salesforce data.",
                enable_retrieval=True,
                created_at=now,
                updated_at=now,
                is_active=True,
            ),
            AgentData(
                agent_id=str(uuid4()),
                name="DataAnalystAgent",
                description="Agent specialized in data analysis and visualization",
                icon="📊",
                tool_count=10,
                sub_agent_count=0,
                system_prompt="You are a data analyst that helps users understand and visualize their data.",
                enable_reasoning=True,
                created_at=now,
                updated_at=now,
                is_active=True,
            ),
        ]

        created_agents = []
        for agent_data in sample_agents:
            try:
                await db.create_agent(agent_data)
                created_agents.append(agent_data)
                print(f"  ✓ Created agent: {agent_data.name} ({agent_data.agent_id})")
            except Exception as e:
                # Agent might already exist
                print(f"  ⚠ Agent {agent_data.name} may already exist: {e}")

        print()

        # Seed conversations
        print("Creating sample conversations...")

        sample_conversations = []
        for i, agent in enumerate(created_agents[:2]):  # Create conversations for first 2 agents
            for j in range(2):  # 2 conversations per agent
                conv_data = ConversationData(
                    conversation_id=str(uuid4()),
                    title=f"Sample Conversation {i+1}-{j+1}",
                    agent_id=agent.agent_id,
                    created_at=now - timedelta(days=i+j),
                    updated_at=now - timedelta(hours=i+j),
                    is_active=True,
                )
                try:
                    await db.create_conversation(conv_data)
                    sample_conversations.append(conv_data)
                    print(f"  ✓ Created conversation: {conv_data.title} ({conv_data.conversation_id})")
                except Exception as e:
                    print(f"  ⚠ Conversation may already exist: {e}")

        print()

        # Seed messages
        print("Creating sample messages...")

        for conv in sample_conversations:
            messages = [
                MessageData(
                    message_id=str(uuid4()),
                    conversation_id=conv.conversation_id,
                    role="user",
                    content="Hello! Can you help me with a task?",
                    timestamp=conv.created_at,
                ),
                MessageData(
                    message_id=str(uuid4()),
                    conversation_id=conv.conversation_id,
                    role="assistant",
                    content="Of course! I'd be happy to help. What would you like assistance with?",
                    timestamp=conv.created_at + timedelta(seconds=2),
                ),
                MessageData(
                    message_id=str(uuid4()),
                    conversation_id=conv.conversation_id,
                    role="user",
                    content="I need to analyze some data.",
                    timestamp=conv.created_at + timedelta(seconds=5),
                ),
                MessageData(
                    message_id=str(uuid4()),
                    conversation_id=conv.conversation_id,
                    role="assistant",
                    content="I can help you with data analysis. What type of data are you working with?",
                    timestamp=conv.created_at + timedelta(seconds=7),
                ),
            ]

            for msg in messages:
                try:
                    await db.create_message(msg)
                    print(f"  ✓ Created message in {conv.title}")
                except Exception as e:
                    print(f"  ⚠ Message may already exist: {e}")

        print()
        print("=" * 70)
        print("✅ Database seeding completed!")
        print("=" * 70)
        print()
        print("Sample data created:")
        print(f"  - {len(created_agents)} agents")
        print(f"  - {len(sample_conversations)} conversations")
        print(f"  - {len(sample_conversations) * 4} messages")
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
