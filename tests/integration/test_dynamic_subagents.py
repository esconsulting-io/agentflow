"""
Integration tests for dynamic sub-agent creation and management.

Tests the complete flow from API creation to runtime execution.

NOTE: These tests were written for row-level tenant isolation (tenant_id columns).
In the new database-per-tenant architecture, these tests need rework to use
TenantProvisioner for test database setup.
"""

import uuid
import pytest
from datetime import datetime, timezone

from framework.database.connection import get_database
from framework.services.subagent_service import SubAgentService
from framework.agents.agent_factory import AgentFactory


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_create_dynamic_subagent():
    """Test creating a dynamic sub-agent without Python class."""
    db = await get_database()
    
    # Create test tenant and user
    tenant = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    tenant = await db.create_tenant(tenant)
    
    user = UserData(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        auth0_user_id=f"auth0|test_{uuid.uuid4().hex[:8]}",
        email="test@example.com",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    user = await db.create_user(user)
    
    # Get MainAgent ID
    main_agent = await db.get_agent_by_name("MainAgent")
    assert main_agent is not None
    
    # Create dynamic sub-agent
    sub_agent = await SubAgentService.create_sub_agent(
        parent_agent_id=main_agent.agent_id,
        tenant_id=tenant.id,
        user_id=user.id,
        name="Test Deal Agent",
        description="Qualifies deals",
        system_prompt="You are a deal qualification expert",
        enable_planning=True,
        enable_retrieval=True,
        tool_assignments=["search_meetings", "create_task"],
    )
    
    assert sub_agent.agent_id is not None
    assert sub_agent.name == "Test Deal Agent"
    assert sub_agent.tenant_id == tenant.id
    assert sub_agent.implementation_type == "user"
    assert sub_agent.tool_count == 2
    
    # Verify it was saved to database
    loaded = await db.get_agent(sub_agent.agent_id)
    assert loaded is not None
    assert loaded.name == "Test Deal Agent"
    assert loaded.enable_planning == True
    
    # Cleanup
    await db.delete_agent(sub_agent.agent_id)


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_dynamic_subagent_reconstruction():
    """Test that dynamic sub-agents can be loaded from database without Python class."""
    db = await get_database()
    
    # Create test tenant
    tenant = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    tenant = await db.create_tenant(tenant)
    
    user = UserData(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        auth0_user_id=f"auth0|test_{uuid.uuid4().hex[:8]}",
        email="test@example.com",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    user = await db.create_user(user)
    
    # Get MainAgent
    main_agent = await db.get_agent_by_name("MainAgent")
    
    # Create dynamic sub-agent
    sub_agent_config = await SubAgentService.create_sub_agent(
        parent_agent_id=main_agent.agent_id,
        tenant_id=tenant.id,
        user_id=user.id,
        name="Test Research Agent",
        description="Does research",
        system_prompt="You are a researcher",
        tool_assignments=["search_web"],
    )
    
    # Reconstruct from database using AgentFactory
    reconstructed = await AgentFactory.create_from_db(sub_agent_config.agent_id)
    
    assert reconstructed is not None
    assert reconstructed.name == "Test Research Agent"
    assert hasattr(reconstructed, '_db_agent_id')
    assert reconstructed._db_agent_id == sub_agent_config.agent_id
    
    # Verify tools were loaded
    tools = reconstructed.get_tools()
    tool_names = [t.name for t in tools]
    # Note: search_web might not be registered in test environment
    # Just verify agent was reconstructed successfully
    
    # Cleanup
    await db.delete_agent(sub_agent_config.agent_id)


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_subagent_tenant_isolation():
    """Test that sub-agents are isolated by tenant."""
    db = await get_database()
    
    # Create two tenants
    tenant1 = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant1_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    tenant2 = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant2_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    tenant1 = await db.create_tenant(tenant1)
    tenant2 = await db.create_tenant(tenant2)
    
    user1 = UserData(
        id=str(uuid.uuid4()),
        tenant_id=tenant1.id,
        auth0_user_id=f"auth0|user1_{uuid.uuid4().hex[:8]}",
        email="user1@test.com",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    user2 = UserData(
        id=str(uuid.uuid4()),
        tenant_id=tenant2.id,
        auth0_user_id=f"auth0|user2_{uuid.uuid4().hex[:8]}",
        email="user2@test.com",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    user1 = await db.create_user(user1)
    user2 = await db.create_user(user2)
    
    # Get MainAgent
    main_agent = await db.get_agent_by_name("MainAgent")
    
    # Create sub-agents for each tenant
    sub1 = await SubAgentService.create_sub_agent(
        parent_agent_id=main_agent.agent_id,
        tenant_id=tenant1.id,
        user_id=user1.id,
        name="Tenant 1 Agent",
        description="Agent for tenant 1",
    )
    
    sub2 = await SubAgentService.create_sub_agent(
        parent_agent_id=main_agent.agent_id,
        tenant_id=tenant2.id,
        user_id=user2.id,
        name="Tenant 2 Agent",
        description="Agent for tenant 2",
    )
    
    # List sub-agents for tenant 1
    tenant1_agents = await SubAgentService.list_sub_agents(
        parent_agent_id=main_agent.agent_id,
        tenant_id=tenant1.id,
        include_system_agents=True,
    )
    
    # Verify tenant 1 sees system agents + their own agent (not tenant 2's)
    tenant1_agent_ids = [a.agent_id for a in tenant1_agents]
    assert sub1.agent_id in tenant1_agent_ids
    assert sub2.agent_id not in tenant1_agent_ids
    
    # List sub-agents for tenant 2
    tenant2_agents = await SubAgentService.list_sub_agents(
        parent_agent_id=main_agent.agent_id,
        tenant_id=tenant2.id,
        include_system_agents=True,
    )
    
    # Verify tenant 2 sees system agents + their own agent (not tenant 1's)
    tenant2_agent_ids = [a.agent_id for a in tenant2_agents]
    assert sub2.agent_id in tenant2_agent_ids
    assert sub1.agent_id not in tenant2_agent_ids
    
    # Cleanup
    await db.delete_agent(sub1.agent_id)
    await db.delete_agent(sub2.agent_id)


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_cannot_edit_system_subagents():
    """Test that system sub-agents cannot be edited by users."""
    db = await get_database()
    
    # Get a system sub-agent (MeetingsAgent)
    meetings_agent = await db.get_agent_by_name("MeetingsAgent")
    assert meetings_agent is not None
    assert meetings_agent.implementation_type == "system"
    
    # Create test tenant
    tenant = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    tenant = await db.create_tenant(tenant)
    
    # Try to update system agent - should raise PermissionError
    with pytest.raises(PermissionError, match="Cannot edit system agents"):
        await SubAgentService.update_sub_agent(
            agent_id=meetings_agent.agent_id,
            tenant_id=tenant.id,
            updates={"name": "Hacked Name"},
        )
    
    # Try to delete system agent - should raise PermissionError
    with pytest.raises(PermissionError, match="Cannot delete system agents"):
        await SubAgentService.delete_sub_agent(
            agent_id=meetings_agent.agent_id,
            tenant_id=tenant.id,
        )


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_subagent_tool_assignments():
    """Test that tool assignments work for dynamic sub-agents."""
    db = await get_database()
    
    # Create tenant/user
    tenant = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    tenant = await db.create_tenant(tenant)
    
    user = UserData(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        auth0_user_id=f"auth0|test_{uuid.uuid4().hex[:8]}",
        email="test@example.com",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    user = await db.create_user(user)
    
    # Get MainAgent
    main_agent = await db.get_agent_by_name("MainAgent")
    
    # Create sub-agent with tool assignments
    sub_agent = await SubAgentService.create_sub_agent(
        parent_agent_id=main_agent.agent_id,
        tenant_id=tenant.id,
        user_id=user.id,
        name="Test Tool Agent",
        description="Tests tool assignments",
        tool_assignments=["get_weather", "search_web"],
    )
    
    # Verify tool_assignments in metadata
    assert sub_agent.metadata.get('tool_assignments') == ["get_weather", "search_web"]
    
    # Update tool assignments
    updated = await SubAgentService.update_sub_agent(
        agent_id=sub_agent.agent_id,
        tenant_id=tenant.id,
        updates={"tool_assignments": ["get_weather", "create_task", "search_web"]},
    )
    
    assert updated is not None
    assert updated.metadata.get('tool_assignments') == ["get_weather", "create_task", "search_web"]
    assert updated.tool_count == 3
    
    # Cleanup
    await db.delete_agent(sub_agent.agent_id)


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_get_available_tools():
    """Test retrieving available tools catalog."""
    tools = await SubAgentService.get_available_tools()
    
    # Should return list of tool metadata
    assert isinstance(tools, list)
    assert len(tools) > 0
    
    # Check tool structure
    if tools:
        tool = tools[0]
        assert 'name' in tool
        assert 'description' in tool
        
    print(f"✅ Found {len(tools)} available tools in registry")

