"""
Multi-Tenant Isolation Tests

NOTE: These tests were written for row-level tenant isolation (tenant_id columns).
In the new database-per-tenant architecture (matching Syncly API), tenant isolation
is handled at the database level - each tenant has their own PostgreSQL database.

These tests need to be rewritten to:
1. Use TenantProvisioner to create separate test databases
2. Use TenantDatabase to connect to each test database
3. Verify isolation at the database level, not row level

For now, these tests are skipped pending architectural rework.
"""

import uuid
import pytest
from datetime import datetime, timezone

from framework.database.connection import get_database
from framework.database.base import ConversationData
from framework.services.conversation_service import ConversationService
from framework.services.access_control_service import AccessControlService


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_tenant_isolation():
    """Test that conversations are isolated by tenant."""
    db = await get_database()
    
    # Create two tenants
    tenant1 = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant_1_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    tenant2 = TenantData(
        id=str(uuid.uuid4()),
        name=f"test_tenant_2_{uuid.uuid4().hex[:8]}",
        auth0_tenant_id=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    
    tenant1 = await db.create_tenant(tenant1)
    tenant2 = await db.create_tenant(tenant2)
    
    # Create conversations in each tenant
    conv1 = await ConversationService.create_conversation(
        tenant_id=tenant1.id,
        user_id=None,
        conversation_id=f"conv_tenant1_{uuid.uuid4().hex[:8]}",
        title="Tenant 1 Conversation",
    )
    
    conv2 = await ConversationService.create_conversation(
        tenant_id=tenant2.id,
        user_id=None,
        conversation_id=f"conv_tenant2_{uuid.uuid4().hex[:8]}",
        title="Tenant 2 Conversation",
    )
    
    # Verify tenant 1 can only see their conversations
    tenant1_convs = await ConversationService.list_conversations(tenant_id=tenant1.id)
    assert len([c for c in tenant1_convs if c.conversation_id == conv1.conversation_id]) == 1
    assert len([c for c in tenant1_convs if c.conversation_id == conv2.conversation_id]) == 0
    
    # Verify tenant 2 can only see their conversations
    tenant2_convs = await ConversationService.list_conversations(tenant_id=tenant2.id)
    assert len([c for c in tenant2_convs if c.conversation_id == conv2.conversation_id]) == 1
    assert len([c for c in tenant2_convs if c.conversation_id == conv1.conversation_id]) == 0
    
    # Verify cross-tenant access is denied
    has_access = await AccessControlService.verify_conversation_access(
        conv1.conversation_id, tenant2.id
    )
    assert has_access is False
    
    # Verify same-tenant access is allowed
    has_access = await AccessControlService.verify_conversation_access(
        conv1.conversation_id, tenant1.id
    )
    assert has_access is True
    
    # Cleanup
    await db.delete_conversation(conv1.conversation_id)
    await db.delete_conversation(conv2.conversation_id)
    # Note: Can't easily delete tenants due to FK constraints, but test data is isolated


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_user_level_isolation():
    """Test that user-level filtering works within a tenant."""
    db = await get_database()
    
    # Create tenant and two users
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
    
    user1 = UserData(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        auth0_user_id=f"auth0|test_user1_{uuid.uuid4().hex[:8]}",
        email="user1@test.com",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    user2 = UserData(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        auth0_user_id=f"auth0|test_user2_{uuid.uuid4().hex[:8]}",
        email="user2@test.com",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        is_active=True,
        metadata={}
    )
    
    user1 = await db.create_user(user1)
    user2 = await db.create_user(user2)
    
    # Create conversations for each user
    conv1 = await ConversationService.create_conversation(
        tenant_id=tenant.id,
        user_id=user1.id,
        conversation_id=f"conv_user1_{uuid.uuid4().hex[:8]}",
        title="User 1 Conversation",
    )
    
    conv2 = await ConversationService.create_conversation(
        tenant_id=tenant.id,
        user_id=user2.id,
        conversation_id=f"conv_user2_{uuid.uuid4().hex[:8]}",
        title="User 2 Conversation",
    )
    
    # Verify user 1 only sees their conversations when filtered by user
    user1_convs = await ConversationService.list_conversations(
        tenant_id=tenant.id,
        user_id=user1.id
    )
    assert len([c for c in user1_convs if c.conversation_id == conv1.conversation_id]) == 1
    assert len([c for c in user1_convs if c.conversation_id == conv2.conversation_id]) == 0
    
    # Verify user 2 only sees their conversations when filtered by user
    user2_convs = await ConversationService.list_conversations(
        tenant_id=tenant.id,
        user_id=user2.id
    )
    assert len([c for c in user2_convs if c.conversation_id == conv2.conversation_id]) == 1
    assert len([c for c in user2_convs if c.conversation_id == conv1.conversation_id]) == 0
    
    # Verify tenant-level query sees both (no user filter)
    all_convs = await ConversationService.list_conversations(tenant_id=tenant.id)
    assert len([c for c in all_convs if c.conversation_id == conv1.conversation_id]) == 1
    assert len([c for c in all_convs if c.conversation_id == conv2.conversation_id]) == 1
    
    # Cleanup
    await db.delete_conversation(conv1.conversation_id)
    await db.delete_conversation(conv2.conversation_id)


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_access_control_service():
    """Test AccessControlService methods."""
    db = await get_database()
    
    # Create tenant and conversation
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
    
    conv = await ConversationService.create_conversation(
        tenant_id=tenant.id,
        user_id=None,
        conversation_id=f"conv_test_{uuid.uuid4().hex[:8]}",
        title="Test Conversation",
    )
    
    # Test verify_conversation_access
    has_access = await AccessControlService.verify_conversation_access(
        conv.conversation_id, tenant.id
    )
    assert has_access is True
    
    # Test with wrong tenant
    fake_tenant_id = str(uuid.uuid4())
    has_access = await AccessControlService.verify_conversation_access(
        conv.conversation_id, fake_tenant_id
    )
    assert has_access is False
    
    # Test require_conversation_access (should not raise)
    await AccessControlService.require_conversation_access(conv.conversation_id, tenant.id)
    
    # Test require_conversation_access with wrong tenant (should raise)
    with pytest.raises(Exception):  # HTTPException
        await AccessControlService.require_conversation_access(
            conv.conversation_id, fake_tenant_id
        )
    
    # Cleanup
    await db.delete_conversation(conv.conversation_id)


@pytest.mark.skip(reason="Needs rework for database-per-tenant architecture")
@pytest.mark.asyncio
async def test_existing_data_migrated():
    """Verify existing conversations were migrated to default tenant."""
    db = await get_database()
    
    # Get default tenant
    from framework.utils.tenant_utils import get_default_tenant_id
    default_tenant_id = await get_default_tenant_id()
    
    # List all conversations
    all_convs = await ConversationService.list_conversations(
        tenant_id=default_tenant_id,
        limit=1000
    )
    
    # Verify all have tenant_id
    for conv in all_convs:
        assert conv.tenant_id is not None
        assert conv.tenant_id == default_tenant_id
    
    print(f"✅ Verified {len(all_convs)} conversations have tenant_id = default")

