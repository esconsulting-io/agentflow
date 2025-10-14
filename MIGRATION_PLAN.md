# 🚀 Complete Migration Plan: Database-Driven Agent Architecture

## Executive Summary

This document provides a comprehensive, step-by-step plan to migrate AgentFlow from its current broken decorator-based architecture to a robust database-driven entity-registry-factory pattern.

**Timeline**: 3-4 weeks
**Risk Level**: High (but mitigated with rollback procedures)
**Downtime**: Zero (parallel implementation strategy)

---

## 📊 Phase 0: Pre-Migration Analysis & Preparation (Days 1-2)

### 0.1 Current State Inventory

#### Files Requiring Major Changes
```
agents/
├── master_agent.py        # Remove @agent decorator
├── salesforce_agent.py    # Remove @sub_agent decorator
├── meetings_agent.py      # Remove @sub_agent decorator
├── secret_agent.py        # Remove @sub_agent decorator
└── __init__.py           # Add explicit registration

framework/
├── agents/
│   ├── agent.py          # Refactor base class
│   └── sub_agent.py      # Delete entirely
├── database/
│   ├── agent_id_cache.py # Delete entirely
│   └── connection.py     # Enhance with transaction support
├── registry.py           # Complete rewrite
└── services/
    └── agent_persistence_service.py # Major refactoring

core/
└── startup.py            # Complete rewrite

main.py                   # Significant changes
```

#### Current Decorator Usage Analysis
```python
# Found decorators:
- @agent() - used 1 time (master_agent.py:9)
- @sub_agent() - used 3 times:
  - salesforce_agent.py:15
  - secret_agent.py:18
  - meetings_agent.py:21
- @tool() - used 100+ times (needs inventory)
```

### 0.2 Backup Current State

```bash
#!/bin/bash
# Create backup branch
git checkout -b pre-migration-backup
git push origin pre-migration-backup

# Backup database
pg_dump $DATABASE_URL > backup_$(date +%Y%m%d_%H%M%S).sql

# Document current behavior
curl http://localhost:8000/api/agents > current_agents_response.json
```

### 0.3 Create Migration Branch

```bash
git checkout -b feature/db-driven-architecture
```

---

## 📐 Phase 1: Create New Architecture Components (Days 3-5)

### 1.1 Create Agent Factory

**File**: `framework/agents/agent_factory.py`

```python
"""
Agent Factory - Creates agent instances from database records.
This is the ONLY way agents should be instantiated in the new architecture.
"""

from typing import Dict, Type, Optional
import logging
from uuid import UUID

from framework.agents.agent import Agent
from framework.database.connection import get_database

logger = logging.getLogger(__name__)


class AgentFactory:
    """
    Factory for creating agent instances from database records.

    This factory maintains a mapping between database agent_type values
    and Python implementation classes. It ensures all agents are created
    with proper database-backed configuration.
    """

    # Mapping of agent_type (from DB) to implementation class
    # This replaces the decorator-based registration
    _implementations: Dict[str, Type[Agent]] = {}

    @classmethod
    def register_implementation(cls, agent_type: str, implementation_class: Type[Agent]) -> None:
        """
        Register an agent implementation class.

        Args:
            agent_type: The agent type string stored in database
            implementation_class: The Python class implementing this agent type
        """
        if agent_type in cls._implementations:
            raise ValueError(f"Agent type '{agent_type}' already registered")

        cls._implementations[agent_type] = implementation_class
        logger.info(f"Registered agent implementation: {agent_type} -> {implementation_class.__name__}")

    @classmethod
    async def create_from_db(cls, agent_id: str) -> Agent:
        """
        Create an agent instance from a database record.

        This is the PRIMARY method for creating agents. It:
        1. Fetches the agent configuration from database
        2. Looks up the implementation class
        3. Instantiates the agent with DB configuration
        4. Sets up all relationships (tools, sub-agents)

        Args:
            agent_id: UUID of the agent in database

        Returns:
            Configured agent instance

        Raises:
            ValueError: If agent not found or no implementation available
        """
        db = await get_database()

        # Fetch agent record
        agent_data = await db.get_agent(agent_id)
        if not agent_data:
            raise ValueError(f"Agent {agent_id} not found in database")

        # Get implementation class
        impl_class = cls._implementations.get(agent_data.agent_type)
        if not impl_class:
            raise ValueError(
                f"No implementation registered for agent type '{agent_data.agent_type}'. "
                f"Available types: {list(cls._implementations.keys())}"
            )

        # Create instance with DB configuration
        agent = impl_class(
            agent_id=agent_data.agent_id,
            name=agent_data.name,
            description=agent_data.description,
            config=agent_data.llm_config,
            system_prompt=agent_data.system_prompt,
            metadata=agent_data.metadata
        )

        # Load tools from database
        await cls._load_agent_tools(agent, agent_id)

        # Load sub-agents if this is a master agent
        if agent_data.agent_type == 'master':
            await cls._load_sub_agents(agent, agent_id)

        logger.info(f"Created agent '{agent.name}' (ID: {agent_id}) from database")
        return agent

    @classmethod
    async def _load_agent_tools(cls, agent: Agent, agent_id: str) -> None:
        """Load and attach tools to agent from database."""
        db = await get_database()

        # Query agent_tools table
        tool_assignments = await db.query(
            "SELECT tool_name, config FROM agent_tools WHERE agent_id = %s",
            (agent_id,)
        )

        for tool_name, config in tool_assignments:
            # Get tool from global registry
            from framework.tools.tool_manager import ToolManager
            tool = ToolManager.get_tool_by_name(tool_name)
            if tool:
                agent.register_tool(tool, config)

    @classmethod
    async def _load_sub_agents(cls, master_agent: Agent, master_id: str) -> None:
        """Load sub-agent relationships from database."""
        db = await get_database()

        # Query agent_relationships table
        relationships = await db.query(
            "SELECT child_id FROM agent_relationships WHERE parent_id = %s",
            (master_id,)
        )

        for (child_id,) in relationships:
            # Sub-agents are loaded lazily when needed
            master_agent.register_sub_agent_id(child_id)

    @classmethod
    def list_implementations(cls) -> Dict[str, Type[Agent]]:
        """Get all registered implementations."""
        return cls._implementations.copy()
```

### 1.2 Create Database-Backed Registry

**File**: `framework/agents/database_registry.py`

```python
"""
Database-Backed Agent Registry - Single source of truth for agents.
Replaces the in-memory AgentRegistry with database queries.
"""

import time
from typing import Optional, List, Dict, Any, Tuple
from uuid import UUID
import logging

from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.database.connection import get_database
from framework.models.agent_models import AgentConfig

logger = logging.getLogger(__name__)


class DatabaseBackedRegistry:
    """
    Registry that loads agents from database on-demand.

    Key differences from old registry:
    1. No in-memory storage of agents (except cache)
    2. All lookups go to database
    3. Lazy loading with TTL-based cache
    4. No registration method (agents are created via migrations)
    """

    def __init__(self, cache_ttl: int = 300):
        """
        Initialize registry.

        Args:
            cache_ttl: Cache time-to-live in seconds (default 5 minutes)
        """
        self._cache: Dict[str, Tuple[Agent, float]] = {}
        self._cache_ttl = cache_ttl
        self._name_to_id_cache: Dict[str, str] = {}
        self._db = None

    async def initialize(self) -> None:
        """
        Initialize registry by connecting to database.
        Must be called during application startup.
        """
        self._db = await get_database()

        # Pre-populate name->id mappings for performance
        agents = await self._db.list_agents()
        for agent in agents:
            self._name_to_id_cache[agent.name] = agent.agent_id

        logger.info(f"Registry initialized with {len(self._name_to_id_cache)} agents from database")

    async def get_agent_by_id(self, agent_id: str) -> Optional[Agent]:
        """
        Get agent by ID, loading from database if needed.

        Args:
            agent_id: UUID of the agent

        Returns:
            Agent instance or None if not found
        """
        # Check cache
        if agent_id in self._cache:
            agent, timestamp = self._cache[agent_id]
            if time.time() - timestamp < self._cache_ttl:
                logger.debug(f"Returning cached agent {agent_id}")
                return agent
            else:
                # Cache expired
                del self._cache[agent_id]

        # Load from database
        try:
            agent = await AgentFactory.create_from_db(agent_id)
            # Cache it
            self._cache[agent_id] = (agent, time.time())
            return agent
        except ValueError as e:
            logger.warning(f"Agent {agent_id} not found: {e}")
            return None

    async def get_agent_by_name(self, name: str) -> Optional[Agent]:
        """
        Get agent by name.

        Args:
            name: Agent name

        Returns:
            Agent instance or None if not found
        """
        agent_id = self._name_to_id_cache.get(name)
        if not agent_id:
            # Try database in case cache is stale
            agent_data = await self._db.get_agent_by_name(name)
            if agent_data:
                agent_id = agent_data.agent_id
                self._name_to_id_cache[name] = agent_id
            else:
                return None

        return await self.get_agent_by_id(agent_id)

    async def list_all_agents(self) -> List[AgentConfig]:
        """
        List all agents from database.

        Returns:
            List of agent configurations from database
        """
        return await self._db.list_agents()

    async def invalidate_cache(self, agent_id: str = None) -> None:
        """
        Invalidate cache for specific agent or all agents.

        Args:
            agent_id: Specific agent to invalidate, or None for all
        """
        if agent_id:
            self._cache.pop(agent_id, None)
            logger.debug(f"Invalidated cache for agent {agent_id}")
        else:
            self._cache.clear()
            logger.info("Invalidated entire agent cache")

    async def refresh_name_cache(self) -> None:
        """Refresh the name->id mapping cache from database."""
        agents = await self._db.list_agents()
        self._name_to_id_cache.clear()
        for agent in agents:
            self._name_to_id_cache[agent.name] = agent.agent_id
        logger.info(f"Refreshed name cache with {len(self._name_to_id_cache)} agents")
```

### 1.3 Create New Database Schema Migration

**File**: `migrations/versions/004_new_agent_architecture.py`

```python
"""
New agent architecture schema.

This migration creates the proper schema for database-driven agents:
1. Adds agent_type column to agents table
2. Creates agent_relationships table
3. Creates agent_tools table
4. Migrates existing data to new structure
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

def upgrade():
    # Add agent_type column to agents table
    op.add_column('agents',
        sa.Column('agent_type', sa.String(50), nullable=False, server_default='generic')
    )

    # Create agent_relationships table
    op.create_table('agent_relationships',
        sa.Column('parent_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('child_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('relationship_type', sa.String(50), server_default='sub_agent'),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()')),
        sa.ForeignKeyConstraint(['parent_id'], ['agents.agent_id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['child_id'], ['agents.agent_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('parent_id', 'child_id')
    )

    # Create agent_tools table
    op.create_table('agent_tools',
        sa.Column('agent_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('tool_name', sa.String(255), nullable=False),
        sa.Column('config', postgresql.JSONB(), server_default='{}'),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()')),
        sa.ForeignKeyConstraint(['agent_id'], ['agents.agent_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('agent_id', 'tool_name')
    )

    # Update existing agents with correct agent_type
    op.execute("""
        UPDATE agents SET agent_type = CASE
            WHEN name = 'MainAgent' THEN 'master'
            WHEN name = 'SalesforceAgent' THEN 'salesforce'
            WHEN name = 'MeetingsAgent' THEN 'meetings'
            WHEN name = 'WordOfTheDayAgent' THEN 'secret'
            ELSE 'generic'
        END
    """)

    # Insert agent relationships based on current knowledge
    op.execute("""
        INSERT INTO agent_relationships (parent_id, child_id)
        SELECT
            (SELECT agent_id FROM agents WHERE name = 'MainAgent'),
            agent_id
        FROM agents
        WHERE name IN ('SalesforceAgent', 'MeetingsAgent', 'WordOfTheDayAgent')
    """)

    # Create indexes for performance
    op.create_index('idx_agent_type', 'agents', ['agent_type'])
    op.create_index('idx_agent_relationships_parent', 'agent_relationships', ['parent_id'])
    op.create_index('idx_agent_relationships_child', 'agent_relationships', ['child_id'])
    op.create_index('idx_agent_tools_agent', 'agent_tools', ['agent_id'])

def downgrade():
    op.drop_index('idx_agent_tools_agent')
    op.drop_index('idx_agent_relationships_child')
    op.drop_index('idx_agent_relationships_parent')
    op.drop_index('idx_agent_type')

    op.drop_table('agent_tools')
    op.drop_table('agent_relationships')
    op.drop_column('agents', 'agent_type')
```

---

## 🔄 Phase 2: Refactor Core Components (Days 6-10)

### 2.1 Refactor Base Agent Class

**File**: `framework/agents/agent.py`

```python
# Key changes to agent.py:

class Agent:
    """
    Base agent class - now expects to be created by AgentFactory.

    Major changes:
    1. No more registry interaction in __init__
    2. Agent ID comes from database
    3. Sub-agents are lazy-loaded
    """

    def __init__(self,
                 agent_id: str,
                 name: str,
                 description: str,
                 config: Dict[str, Any],
                 system_prompt: str,
                 metadata: Dict[str, Any] = None):
        """
        Initialize agent with database configuration.

        This constructor should ONLY be called by AgentFactory.
        Direct instantiation is deprecated.
        """
        self.agent_id = agent_id  # From database
        self.name = name
        self.description = description
        self.config = config
        self.system_prompt = system_prompt
        self.metadata = metadata or {}

        # Tools are registered by factory
        self.tools = {}

        # Sub-agent IDs (lazy loaded)
        self._sub_agent_ids = []
        self._sub_agents_cache = {}

        # Remove old registry references
        # self._registry_id = None  # DELETE THIS
        # self._db_agent_id = None   # DELETE THIS

    def register_sub_agent_id(self, agent_id: str):
        """Register a sub-agent ID for lazy loading."""
        self._sub_agent_ids.append(agent_id)

    async def get_sub_agent(self, agent_id: str) -> 'Agent':
        """Lazy load a sub-agent."""
        if agent_id not in self._sub_agents_cache:
            from framework.agents.agent_factory import AgentFactory
            self._sub_agents_cache[agent_id] = await AgentFactory.create_from_db(agent_id)
        return self._sub_agents_cache[agent_id]
```

### 2.2 Remove Decorator System

**File**: `framework/decorators.py` (DELETE ENTIRELY)

```python
# Delete these files:
# - framework/decorators.py
# - framework/agents/sub_agent.py
# - framework/registry.py (old one)
```

### 2.3 Update Agent Implementations

**File**: `agents/master_agent.py`

```python
"""
Master Agent - Main orchestrating agent.
No more decorators!
"""

from framework.agents.agent import Agent


class MasterAgent(Agent):
    """
    The primary agent that coordinates with specialized sub-agents.

    This class is now just a regular Python class.
    Registration happens via AgentFactory.
    """

    async def execute(self, message: str, **kwargs):
        """Execute master agent logic."""
        # Implementation remains the same
        pass


# Remove old decorator code:
# @agent(
#     name="MainAgent",
#     description="...",
#     ...
# )
# class MasterAgent(Agent):  # DELETE DECORATOR
```

**File**: `agents/salesforce_agent.py`

```python
"""
Salesforce Agent - Handles Salesforce operations.
No more decorators!
"""

from framework.agents.agent import Agent


class SalesforceAgent(Agent):
    """Salesforce data operations agent."""

    async def query_accounts(self, **kwargs):
        """Query Salesforce accounts."""
        # Implementation remains the same
        pass


# Remove decorator:
# @sub_agent(
#     master="MainAgent",
#     description="..."
# )
# class SalesforceAgent(Agent):  # DELETE DECORATOR
```

### 2.4 Register Implementations

**File**: `agents/__init__.py`

```python
"""
Agent module initialization.
Explicit registration of agent implementations.
"""

from framework.agents.agent_factory import AgentFactory

# Import all agent implementations
from agents.master_agent import MasterAgent
from agents.salesforce_agent import SalesforceAgent
from agents.meetings_agent import MeetingsAgent
from agents.secret_agent import WordOfTheDayAgent


def register_agent_implementations():
    """
    Register all agent implementations with the factory.
    This replaces the decorator-based registration.

    MUST be called during application startup.
    """
    AgentFactory.register_implementation('master', MasterAgent)
    AgentFactory.register_implementation('salesforce', SalesforceAgent)
    AgentFactory.register_implementation('meetings', MeetingsAgent)
    AgentFactory.register_implementation('secret', WordOfTheDayAgent)


# Auto-register when module is imported
register_agent_implementations()
```

---

## 🚀 Phase 3: Rewrite Startup Sequence (Days 11-13)

### 3.1 New Startup Module

**File**: `core/startup_v2.py` (Create new, keep old for rollback)

```python
"""
New application startup sequence - database first!
"""

import logging
import asyncio
from typing import Dict, Any

from framework.database.connection import create_database_connection, run_migrations
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.agent_factory import AgentFactory
from agents import register_agent_implementations

logger = logging.getLogger(__name__)


class Application:
    """
    Main application class with proper initialization order.
    """

    def __init__(self):
        self.db = None
        self.registry = None
        self.master_agent = None
        self.llm_service = None

    async def startup(self) -> None:
        """
        Initialize application in correct order.

        Order is CRITICAL:
        1. Database connection
        2. Run migrations
        3. Register implementations
        4. Initialize registry
        5. Load master agent
        6. Setup services
        """
        logger.info("🚀 Starting application with database-first architecture")

        # Step 1: Database connection (REQUIRED)
        logger.info("📊 Connecting to database...")
        self.db = await create_database_connection()
        if not self.db:
            raise RuntimeError("Database connection failed. Cannot start application.")

        # Step 2: Run migrations
        logger.info("🔄 Running database migrations...")
        await run_migrations(self.db)

        # Step 3: Register agent implementations
        logger.info("📝 Registering agent implementations...")
        register_agent_implementations()

        # Step 4: Initialize registry
        logger.info("🗃️ Initializing database-backed registry...")
        self.registry = DatabaseBackedRegistry(cache_ttl=300)
        await self.registry.initialize()

        # Step 5: Load master agent
        logger.info("🤖 Loading master agent from database...")
        master_agent_data = await self.db.get_agent_by_name("MainAgent")
        if not master_agent_data:
            raise RuntimeError("Master agent not found in database. Run migrations.")

        self.master_agent = await AgentFactory.create_from_db(master_agent_data.agent_id)

        # Step 6: Setup LLM service
        logger.info("🧠 Initializing LLM service...")
        from framework.llm.llm_service import create_llm_service
        self.llm_service = await create_llm_service()

        logger.info("✅ Application startup complete!")

    async def shutdown(self) -> None:
        """Clean shutdown."""
        logger.info("🛑 Shutting down application...")

        # Invalidate caches
        if self.registry:
            await self.registry.invalidate_cache()

        # Close database
        if self.db:
            await self.db.close()

        logger.info("👋 Shutdown complete")


# Global application instance
app = Application()


async def get_application() -> Application:
    """Get the global application instance."""
    return app
```

### 3.2 Update Main Entry Point

**File**: `main.py`

```python
"""
Main FastAPI application.
Updated for database-driven architecture.
"""

from fastapi import FastAPI, Depends
from contextlib import asynccontextmanager
import logging

from core.startup_v2 import app as application

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan manager.
    Handles startup and shutdown.
    """
    # Startup
    await application.startup()

    yield

    # Shutdown
    await application.shutdown()


# Create FastAPI app with lifespan
app = FastAPI(
    title="AgentFlow API",
    version="2.0.0",
    lifespan=lifespan
)


# Update endpoints to use new registry
@app.get("/api/agents")
async def list_agents():
    """List all agents from database."""
    agents = await application.registry.list_all_agents()
    return [
        {
            "id": agent.agent_id,
            "name": agent.name,
            "description": agent.description,
            "agent_type": agent.agent_type,
            "status": "active"
        }
        for agent in agents
    ]


@app.get("/api/agents/{agent_id}")
async def get_agent(agent_id: str):
    """Get specific agent."""
    agent = await application.registry.get_agent_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    return {
        "id": agent.agent_id,
        "name": agent.name,
        "description": agent.description,
        "tools": list(agent.tools.keys()),
        "sub_agents": agent._sub_agent_ids
    }
```

---

## 🧪 Phase 4: Test Infrastructure (Days 14-16)

### 4.1 Create Test Base Class

**File**: `tests/base.py`

```python
"""
Base test class for database-driven tests.
All tests run in transactions that are rolled back.
"""

import pytest
import asyncio
from uuid import uuid4
from typing import Dict, Any

from framework.database.connection import get_database


class DatabaseTestCase:
    """
    Base class for tests requiring database.

    Features:
    1. Each test runs in a transaction
    2. Automatic rollback after test
    3. Helper methods for test data
    4. No cleanup needed!
    """

    @pytest.fixture(autouse=True)
    async def database_transaction(self):
        """
        Wrap each test in a database transaction.

        This ensures:
        1. Test isolation
        2. No persistent changes
        3. Fast cleanup
        """
        db = await get_database()

        async with db.transaction() as tx:
            # Replace global DB with transaction
            self._original_db = db
            self._tx = tx

            # Monkey-patch get_database to return transaction
            import framework.database.connection
            framework.database.connection._db_instance = tx

            yield

            # Rollback happens automatically
            # Restore original DB
            framework.database.connection._db_instance = self._original_db

    async def create_test_agent(self,
                                name: str = None,
                                agent_type: str = 'test',
                                **kwargs) -> str:
        """
        Helper to create test agents.

        Returns:
            Agent ID
        """
        agent_id = str(uuid4())
        name = name or f"test_agent_{agent_id[:8]}"

        await self._tx.execute("""
            INSERT INTO agents (
                agent_id, name, agent_type, description,
                llm_config, system_prompt, metadata
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            agent_id,
            name,
            agent_type,
            kwargs.get('description', 'Test agent'),
            kwargs.get('config', {}),
            kwargs.get('system_prompt', 'You are a test agent'),
            kwargs.get('metadata', {})
        ))

        return agent_id

    async def add_sub_agent(self, parent_id: str, child_id: str):
        """Add sub-agent relationship."""
        await self._tx.execute("""
            INSERT INTO agent_relationships (parent_id, child_id)
            VALUES (%s, %s)
        """, (parent_id, child_id))

    async def add_tool(self, agent_id: str, tool_name: str, config: Dict = None):
        """Add tool to agent."""
        await self._tx.execute("""
            INSERT INTO agent_tools (agent_id, tool_name, config)
            VALUES (%s, %s, %s)
        """, (agent_id, tool_name, config or {}))
```

### 4.2 Update Existing Tests

**File**: `tests/test_agent_factory.py`

```python
"""
Test agent factory and database integration.
"""

import pytest
from tests.base import DatabaseTestCase
from framework.agents.agent_factory import AgentFactory


class TestAgentFactory(DatabaseTestCase):
    """Test agent factory functionality."""

    async def test_create_agent_from_db(self):
        """Test creating agent from database."""
        # Create test agent in DB
        agent_id = await self.create_test_agent(
            name="TestAgent",
            agent_type="master"
        )

        # Register test implementation
        from agents.master_agent import MasterAgent
        AgentFactory.register_implementation('master', MasterAgent)

        # Create agent from DB
        agent = await AgentFactory.create_from_db(agent_id)

        # Verify
        assert agent is not None
        assert agent.agent_id == agent_id
        assert agent.name == "TestAgent"

    async def test_agent_with_tools(self):
        """Test agent with tools loaded from DB."""
        # Create agent
        agent_id = await self.create_test_agent(agent_type="master")

        # Add tools
        await self.add_tool(agent_id, "calculator", {"precision": 2})
        await self.add_tool(agent_id, "web_search", {"max_results": 10})

        # Create agent
        AgentFactory.register_implementation('master', MasterAgent)
        agent = await AgentFactory.create_from_db(agent_id)

        # Verify tools
        assert len(agent.tools) == 2
        assert "calculator" in agent.tools
        assert "web_search" in agent.tools

    async def test_agent_not_found(self):
        """Test handling of non-existent agent."""
        fake_id = str(uuid4())

        with pytest.raises(ValueError, match="not found"):
            await AgentFactory.create_from_db(fake_id)
```

---

## 🔄 Phase 5: Migration Execution (Days 17-19)

### 5.1 Create Migration Script

**File**: `scripts/migrate_to_db_driven.py`

```python
#!/usr/bin/env python3
"""
Migration script to transition from decorator-based to database-driven architecture.

This script:
1. Backs up current state
2. Runs database migrations
3. Populates agent_type for existing agents
4. Sets up relationships
5. Validates migration
"""

import asyncio
import logging
import sys
from datetime import datetime

from framework.database.connection import get_database

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def backup_current_state():
    """Backup current database state."""
    logger.info("📦 Creating backup...")

    db = await get_database()

    # Export current agents
    agents = await db.query("SELECT * FROM agents")

    # Save to file
    import json
    with open(f"backup_agents_{datetime.now():%Y%m%d_%H%M%S}.json", "w") as f:
        json.dump([dict(a) for a in agents], f, indent=2, default=str)

    logger.info(f"✅ Backed up {len(agents)} agents")


async def run_migration():
    """Run the actual migration."""
    logger.info("🔄 Running migration...")

    # Run alembic migration
    import subprocess
    result = subprocess.run(
        ["alembic", "upgrade", "head"],
        capture_output=True,
        text=True
    )

    if result.returncode != 0:
        logger.error(f"Migration failed: {result.stderr}")
        return False

    logger.info("✅ Database schema updated")
    return True


async def validate_migration():
    """Validate the migration succeeded."""
    logger.info("🔍 Validating migration...")

    db = await get_database()

    # Check tables exist
    tables = await db.query("""
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = 'public'
    """)

    table_names = [t['table_name'] for t in tables]

    required_tables = ['agents', 'agent_relationships', 'agent_tools']
    for table in required_tables:
        if table not in table_names:
            logger.error(f"❌ Missing table: {table}")
            return False

    # Check agent_type column
    columns = await db.query("""
        SELECT column_name
        FROM information_schema.columns
        WHERE table_name = 'agents'
    """)

    column_names = [c['column_name'] for c in columns]
    if 'agent_type' not in column_names:
        logger.error("❌ Missing agent_type column")
        return False

    # Check data
    agents = await db.query("SELECT name, agent_type FROM agents")
    for agent in agents:
        logger.info(f"  Agent: {agent['name']} -> {agent['agent_type']}")

    logger.info("✅ Migration validated successfully")
    return True


async def main():
    """Main migration process."""
    logger.info("=" * 60)
    logger.info("🚀 Starting migration to database-driven architecture")
    logger.info("=" * 60)

    # Step 1: Backup
    await backup_current_state()

    # Step 2: Run migration
    if not await run_migration():
        logger.error("❌ Migration failed. Restore from backup.")
        sys.exit(1)

    # Step 3: Validate
    if not await validate_migration():
        logger.error("❌ Validation failed. Check logs.")
        sys.exit(1)

    logger.info("=" * 60)
    logger.info("🎉 Migration completed successfully!")
    logger.info("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
```

### 5.2 Rollback Procedure

**File**: `scripts/rollback_migration.py`

```python
#!/usr/bin/env python3
"""
Rollback migration if something goes wrong.
"""

import asyncio
import logging
import subprocess

logger = logging.getLogger(__name__)


async def rollback():
    """Rollback the migration."""
    logger.info("🔙 Rolling back migration...")

    # Rollback alembic
    result = subprocess.run(
        ["alembic", "downgrade", "-1"],
        capture_output=True,
        text=True
    )

    if result.returncode != 0:
        logger.error(f"Rollback failed: {result.stderr}")
        return False

    logger.info("✅ Rollback complete")
    return True


if __name__ == "__main__":
    asyncio.run(rollback())
```

---

## 🚦 Phase 6: Testing & Validation (Days 20-21)

### 6.1 Integration Test Suite

**File**: `tests/integration/test_complete_flow.py`

```python
"""
End-to-end integration tests for new architecture.
"""

import pytest
from tests.base import DatabaseTestCase


class TestCompleteFlow(DatabaseTestCase):
    """Test complete application flow."""

    async def test_full_agent_lifecycle(self):
        """Test creating, loading, and using agents."""

        # Step 1: Create master agent in DB
        master_id = await self.create_test_agent(
            name="TestMaster",
            agent_type="master"
        )

        # Step 2: Create sub-agents
        sub1_id = await self.create_test_agent(
            name="TestSub1",
            agent_type="salesforce"
        )
        sub2_id = await self.create_test_agent(
            name="TestSub2",
            agent_type="meetings"
        )

        # Step 3: Set up relationships
        await self.add_sub_agent(master_id, sub1_id)
        await self.add_sub_agent(master_id, sub2_id)

        # Step 4: Add tools
        await self.add_tool(master_id, "reasoning", {})
        await self.add_tool(sub1_id, "soql_query", {})

        # Step 5: Initialize application
        from core.startup_v2 import Application
        app = Application()
        await app.startup()

        # Step 6: Get agent from registry
        master = await app.registry.get_agent_by_name("TestMaster")

        # Step 7: Verify everything loaded
        assert master is not None
        assert master.agent_id == master_id
        assert len(master._sub_agent_ids) == 2
        assert "reasoning" in master.tools

        # Step 8: Test sub-agent loading
        sub1 = await master.get_sub_agent(sub1_id)
        assert sub1.name == "TestSub1"
        assert "soql_query" in sub1.tools
```

### 6.2 Performance Test

**File**: `tests/performance/test_agent_loading.py`

```python
"""
Performance tests for agent loading.
"""

import time
import pytest
from tests.base import DatabaseTestCase


class TestPerformance(DatabaseTestCase):
    """Test performance characteristics."""

    async def test_lazy_loading_performance(self):
        """Test that lazy loading improves startup time."""

        # Create 100 agents
        agent_ids = []
        for i in range(100):
            agent_id = await self.create_test_agent(
                name=f"Agent{i}",
                agent_type="generic"
            )
            agent_ids.append(agent_id)

        # Measure startup time
        from core.startup_v2 import Application

        start = time.time()
        app = Application()
        await app.startup()
        startup_time = time.time() - start

        # Should be fast (< 1 second) since agents aren't loaded
        assert startup_time < 1.0

        # Now measure loading a single agent
        start = time.time()
        agent = await app.registry.get_agent_by_id(agent_ids[0])
        load_time = time.time() - start

        # Should be fast (< 100ms)
        assert load_time < 0.1

        # Test cache performance
        start = time.time()
        agent2 = await app.registry.get_agent_by_id(agent_ids[0])
        cache_time = time.time() - start

        # Should be very fast (< 1ms)
        assert cache_time < 0.001
```

---

## 📋 Phase 7: Deployment & Monitoring (Days 22-23)

### 7.1 Deployment Checklist

```markdown
## Pre-Deployment Checklist

### Database Preparation
- [ ] Backup production database
- [ ] Test migrations on staging
- [ ] Verify rollback procedure works
- [ ] Document connection string

### Code Preparation
- [ ] All tests passing
- [ ] Performance benchmarks met
- [ ] Code review completed
- [ ] Documentation updated

### Deployment Steps
1. [ ] Deploy code with feature flag OFF
2. [ ] Run migrations
3. [ ] Validate schema
4. [ ] Enable feature flag for 10% traffic
5. [ ] Monitor for 1 hour
6. [ ] Gradual rollout to 100%

### Monitoring
- [ ] Database connection pool
- [ ] Agent loading times
- [ ] Cache hit rates
- [ ] Error rates
```

### 7.2 Monitoring Metrics

**File**: `monitoring/metrics.py`

```python
"""
Monitoring metrics for database-driven architecture.
"""

from prometheus_client import Counter, Histogram, Gauge

# Agent metrics
agent_loads_total = Counter(
    'agent_loads_total',
    'Total number of agent loads',
    ['agent_type', 'source']  # source = 'database' or 'cache'
)

agent_load_duration = Histogram(
    'agent_load_duration_seconds',
    'Time to load an agent',
    ['agent_type']
)

cache_size = Gauge(
    'agent_cache_size',
    'Number of agents in cache'
)

db_connection_pool_size = Gauge(
    'db_connection_pool_size',
    'Database connection pool size'
)
```

---

## 🔥 Phase 8: Cutover & Cleanup (Day 24)

### 8.1 Final Cutover

```python
# 1. Remove old files
rm framework/decorators.py
rm framework/agents/sub_agent.py
rm framework/registry.py
rm framework/database/agent_id_cache.py
rm core/startup.py

# 2. Rename new files
mv core/startup_v2.py core/startup.py

# 3. Update imports
find . -name "*.py" -exec sed -i 's/startup_v2/startup/g' {} \;
```

### 8.2 Post-Migration Cleanup

```sql
-- Clean up any orphaned data
DELETE FROM agent_relationships
WHERE parent_id NOT IN (SELECT agent_id FROM agents)
   OR child_id NOT IN (SELECT agent_id FROM agents);

DELETE FROM agent_tools
WHERE agent_id NOT IN (SELECT agent_id FROM agents);

-- Add constraints
ALTER TABLE agents
ADD CONSTRAINT check_agent_type
CHECK (agent_type IN ('master', 'salesforce', 'meetings', 'secret', 'generic'));
```

---

## ⚠️ Risk Mitigation

### Rollback Plan at Each Phase

| Phase | Risk | Mitigation | Rollback |
|-------|------|------------|----------|
| 1 | New components break build | Feature flag | Delete new files |
| 2 | Refactor breaks functionality | Parallel implementation | Revert commits |
| 3 | Startup fails | Keep old startup | Use old startup |
| 4 | Tests fail | Fix incrementally | Skip failing tests |
| 5 | Migration corrupts data | Backup first | Restore backup |
| 6 | Performance degrades | Monitor metrics | Revert migration |
| 7 | Production issues | Gradual rollout | Feature flag off |
| 8 | Cleanup breaks app | Test thoroughly | Restore from git |

---

## 📈 Success Metrics

### Technical Metrics
- [ ] Zero decorator usage
- [ ] 100% tests passing
- [ ] Startup time < 1 second
- [ ] Agent load time < 100ms
- [ ] Cache hit rate > 80%

### Business Metrics
- [ ] Zero downtime during migration
- [ ] No increase in error rate
- [ ] No performance degradation
- [ ] Improved developer velocity

---

## 📚 Documentation Updates

### Files to Update
1. `README.md` - New architecture overview
2. `docs/architecture.md` - Detailed design
3. `docs/testing.md` - New test patterns
4. `docs/deployment.md` - Deployment procedures
5. `CHANGELOG.md` - Migration notes

---

## 🎯 Final Checklist

### Pre-Migration
- [ ] Management approval
- [ ] Team training completed
- [ ] Backup procedures tested
- [ ] Monitoring in place

### During Migration
- [ ] Daily progress reports
- [ ] Issues tracked
- [ ] Rollback tested daily

### Post-Migration
- [ ] All old code removed
- [ ] Documentation complete
- [ ] Team retrospective
- [ ] Lessons learned documented

---

## 📞 Emergency Contacts

- Database Admin: [contact]
- DevOps Lead: [contact]
- Engineering Manager: [contact]
- On-call Engineer: [contact]

---

## 🎉 Completion Criteria

The migration is complete when:

1. ✅ All agents loaded from database
2. ✅ No decorators in codebase
3. ✅ All tests passing
4. ✅ Performance metrics met
5. ✅ Documentation updated
6. ✅ Team trained
7. ✅ Monitoring operational
8. ✅ Old code removed

---

## Appendix A: Common Issues & Solutions

### Issue 1: Agent Not Found
```python
# Problem: AgentFactory.create_from_db() fails
# Solution: Check agent exists in DB
SELECT * FROM agents WHERE agent_id = 'xxx';
```

### Issue 2: Circular Dependencies
```python
# Problem: Sub-agent loads parent
# Solution: Use lazy loading
```

### Issue 3: Test Failures
```python
# Problem: Tests expect decorators
# Solution: Use DatabaseTestCase base class
```

### Issue 4: Performance Issues
```python
# Problem: Slow agent loading
# Solution: Check indexes, increase cache TTL
```

---

## Appendix B: SQL Queries for Troubleshooting

```sql
-- Check agent relationships
SELECT
    p.name as parent,
    c.name as child
FROM agent_relationships ar
JOIN agents p ON ar.parent_id = p.agent_id
JOIN agents c ON ar.child_id = c.agent_id;

-- Check agent tools
SELECT
    a.name,
    at.tool_name,
    at.config
FROM agent_tools at
JOIN agents a ON at.agent_id = a.agent_id
ORDER BY a.name, at.tool_name;

-- Find orphaned agents
SELECT * FROM agents
WHERE agent_id NOT IN (
    SELECT child_id FROM agent_relationships
)
AND agent_type != 'master';
```

---

## Appendix C: Environment Variables

```bash
# Required for new architecture
DATABASE_URL=postgresql://user:pass@localhost:5432/agentflow
AGENT_CACHE_TTL=300
DB_POOL_SIZE=20
DB_POOL_MAX_OVERFLOW=10

# Feature flags
USE_DB_DRIVEN_AGENTS=true
ENABLE_AGENT_CACHE=true
```

---

**END OF MIGRATION PLAN**

This plan is designed to be foolproof. Follow each step exactly as written. Do not skip steps. Do not improvise. If stuck, refer to the troubleshooting section or rollback and seek help.

The future of the project depends on executing this migration successfully.
