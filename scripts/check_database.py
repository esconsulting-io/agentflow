#!/usr/bin/env python3
"""
Database validation script for AgentFlow.

This script validates the database setup, checks schema, and tests basic operations.
"""

import asyncio
import os
from pathlib import Path
import sys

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
        from framework.catalog.agent_definition_store import AgentDefinitionStore
        from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
        from framework.context.tool_context import get_auth_principal
        from framework.database.connection import get_database, health_check_database
        from framework.database.conversation_store import ConversationStore

        db_healthy = await health_check_database()
        if db_healthy:
            print("✅ Database is healthy and accessible")
        else:
            print("❌ Database health check failed")
            return 1
    except (OSError, RuntimeError, ValueError) as e:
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
        from framework.database.base import ConversationData
        from framework.utils.datetime_utils import utc_now_naive

        test_conv = ConversationData(
            id="test-validation-conv",
            title="Test Conversation",
            origin_type="user_chat",
            created_at=utc_now_naive(),
            updated_at=utc_now_naive(),
        )

        # Try to create and retrieve a conversation
        try:
            await ConversationStore(db).create_conversation(test_conv, current_principal=get_auth_principal)
            retrieved = await ConversationStore(db).get_conversation("test-validation-conv")

            if retrieved and retrieved.id == "test-validation-conv":
                print("    ✅ Conversation CRUD operations work")

                # Clean up test data
                await ConversationStore(db).delete_conversation("test-validation-conv")
            else:
                print("    ❌ Conversation retrieval failed")
                return 1
        except (OSError, RuntimeError, ValueError) as e:
            print(f"    ❌ Conversation operations failed: {e}")
            return 1

        # Test agent operations
        print("  - Testing agent operations...")
        try:
            from framework.models.agent_models import AgentConfig

            test_agent = AgentConfig(
                id="test-validation-agent",
                name="TestValidationAgent",
                description="Test agent for validation",
                icon="test",
                sub_agent_count=0,
                created_at=utc_now_naive(),
                updated_at=utc_now_naive(),
            )

            await AgentCatalogStore(db).create_agent(test_agent)
            retrieved_agent = await AgentDefinitionStore(db).get_agent("test-validation-agent")

            if retrieved_agent and retrieved_agent.id == "test-validation-agent":
                print("    ✅ Agent CRUD operations work")

                # Clean up test data
                await AgentCatalogStore(db).delete_agent("test-validation-agent")
            else:
                print("    ❌ Agent retrieval failed")
                return 1
        except (OSError, RuntimeError, ValueError) as e:
            print(f"    ❌ Agent operations failed: {e}")
            return 1

        print()
        print("✅ All database schema checks passed")

    except (OSError, RuntimeError, ValueError) as e:
        print(f"❌ Schema validation failed: {e}")
        import traceback

        traceback.print_exc()
        return 1

    print()

    # Test agent loading from database
    print("Testing agent loading from database...")
    try:
        # Test loading agents directly from database
        agents = await AgentCatalogStore(db).list_agents(active_only=True, limit=10)
        print(f"  ✅ Loaded {len(agents)} agents from database")

        if agents:
            first_agent = agents[0]
            print(f"  ✅ Sample agent: {first_agent.name} (ID: {first_agent.id})")
        else:
            raise RuntimeError("No active agents found; run migrations to seed default agents")

    except (OSError, RuntimeError, ValueError) as e:
        print(f"  ❌ Agent loading failed: {e}")
        import traceback

        traceback.print_exc()
        return 1

    print()

    # Test conversation service
    print("Testing conversation service...")
    try:
        from framework.conversation_management.conversation_service import ConversationService

        # Test creating conversation
        test_conv = await ConversationService.create_conversation(
            title="Test Service Conversation", agent_id=agents[0].id
        )
        print(f"  ✅ Conversation service create: {test_conv.id}")

        # Test listing conversations
        conversations = await ConversationService.list_conversations(limit=10)
        print(f"  ✅ Listed {len(conversations)} conversations")

        # Clean up
        await ConversationService.delete_conversation(test_conv.id)
        print("  ✅ Cleaned up test conversation")

    except (OSError, RuntimeError, ValueError) as e:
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
    except (OSError, RuntimeError, ValueError) as e:
        print(f"\n❌ Fatal error: {e}", file=sys.stderr)
        import traceback

        traceback.print_exc()
        sys.exit(1)
