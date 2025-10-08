#!/usr/bin/env python3
"""
Database validation script for AgentFlow.

This script validates the database setup, checks schema, and tests basic operations.
"""

import asyncio
import os
import sys
from pathlib import Path

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


async def main():
    """Main validation function."""
    print("=" * 70)
    print("AgentFlow Database Validation")
    print("=" * 70)
    print()

    # Check if DATABASE_URL is set
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        print("❌ DATABASE_URL environment variable is not set")
        print()
        print("To test database functionality, set DATABASE_URL:")
        print('  export DATABASE_URL="postgresql://user:pass@localhost:5432/dbname"')
        print()
        return 1

    print("✅ DATABASE_URL is set")
    print(f"   Connection: {database_url.split('@')[-1] if '@' in database_url else 'local'}")
    print()

    # Test database connection
    print("Testing database connection...")
    try:
        from framework.database.connection import get_database, health_check_database

        db_healthy = await health_check_database()
        if db_healthy:
            print("✅ Database is healthy and accessible")
        else:
            print("❌ Database health check failed")
            return 1
    except Exception as e:
        print(f"❌ Database connection failed: {e}")
        return 1

    print()

    # Check database schema
    print("Checking database schema...")
    try:
        db = await get_database()
        if db is None:
            print("❌ Could not get database instance")
            return 1

        # Test basic operations
        print("  - Testing conversation operations...")
        from datetime import datetime

        from framework.database.base import ConversationData

        test_conv = ConversationData(
            conversation_id="test-validation-conv",
            title="Test Conversation",
            agent_id="test-agent-001",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )

        # Try to create and retrieve a conversation
        try:
            await db.create_conversation(test_conv)
            retrieved = await db.get_conversation("test-validation-conv")

            if retrieved and retrieved.conversation_id == "test-validation-conv":
                print("    ✅ Conversation CRUD operations work")

                # Clean up test data
                await db.delete_conversation("test-validation-conv")
            else:
                print("    ❌ Conversation retrieval failed")
                return 1
        except Exception as e:
            print(f"    ❌ Conversation operations failed: {e}")
            return 1

        # Test agent operations
        print("  - Testing agent operations...")
        try:
            from framework.models.agent_models import AgentConfig

            test_agent = AgentConfig(
                agent_id="test-validation-agent",
                name="TestValidationAgent",
                description="Test agent for validation",
                icon="test",
                tool_count=0,
                sub_agent_count=0,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )

            await db.create_agent(test_agent)
            retrieved_agent = await db.get_agent("test-validation-agent")

            if retrieved_agent and retrieved_agent.agent_id == "test-validation-agent":
                print("    ✅ Agent CRUD operations work")

                # Clean up test data
                await db.delete_agent("test-validation-agent")
            else:
                print("    ❌ Agent retrieval failed")
                return 1
        except Exception as e:
            print(f"    ❌ Agent operations failed: {e}")
            return 1

        print()
        print("✅ All database schema checks passed")

    except Exception as e:
        print(f"❌ Schema validation failed: {e}")
        import traceback

        traceback.print_exc()
        return 1

    print()

    # Test agent persistence service
    print("Testing agent persistence service...")
    try:
        from framework.services.agent_persistence_service import AgentPersistenceService

        # Test default agent creation
        default_agent = await AgentPersistenceService.create_default_agent()
        print(f"  ✅ Default agent created: {default_agent.name} (ID: {default_agent.agent_id})")

        # Test loading agents from database
        agents = await AgentPersistenceService.load_agents_from_database()
        print(f"  ✅ Loaded {len(agents)} agents from database")

        # Clean up test agent if created
        if default_agent.agent_id and default_agent.agent_id.startswith("test-"):
            await db.delete_agent(default_agent.agent_id)

    except Exception as e:
        print(f"  ❌ Agent persistence service failed: {e}")
        import traceback

        traceback.print_exc()
        return 1

    print()

    # Test conversation service
    print("Testing conversation service...")
    try:
        from framework.services.conversation_service import ConversationService

        # Test creating conversation
        test_conv = await ConversationService.create_conversation(
            title="Test Service Conversation", agent_id="test-agent-001"
        )
        print(f"  ✅ Conversation service create: {test_conv.conversation_id}")

        # Test listing conversations
        conversations = await ConversationService.list_conversations(limit=10)
        print(f"  ✅ Listed {len(conversations)} conversations")

        # Clean up
        await ConversationService.delete_conversation(test_conv.conversation_id)
        print("  ✅ Cleaned up test conversation")

    except Exception as e:
        print(f"  ❌ Conversation service failed: {e}")
        import traceback

        traceback.print_exc()
        return 1

    print()

    # Final summary
    print("=" * 70)
    print("✅ All database validations passed successfully!")
    print("=" * 70)
    print()
    print("Database is ready for use.")
    print()

    return 0


if __name__ == "__main__":
    try:
        exit_code = asyncio.run(main())
        sys.exit(exit_code)
    except KeyboardInterrupt:
        print("\n\nInterrupted.")
        sys.exit(130)
    except Exception as e:
        print(f"\n❌ Fatal error: {e}", file=sys.stderr)
        import traceback

        traceback.print_exc()
        sys.exit(1)
