"""
Database module for AgentFlow.

This module provides a unified database interface with support for multiple backends.

For multi-tenant deployments, use TenantDatabase:
    from framework.database import TenantDatabase

    db = TenantDatabase(tenant_name)
    async with db.session() as session:
        # All queries scoped to tenant's database
        ...

For application code, use get_database() which returns the tenant-scoped database
instance based on Auth0 request context (or TENANT env var for workers/scripts).
"""

from framework.database.base import (
    AttachmentData,
    ConversationData,
    ConversationMarkerData,
    ConversationPartData,
    ConversationRunData,
    DatabaseConfig,
    DatabaseInterface,
    ExecutionMetricData,
    PromptBlockData,
)
from framework.database.connection import (
    close_database,
    get_current_tenant,
    get_database,
    health_check_database,
    set_current_tenant,
)
from framework.database.postgresql import PostgreSQLDatabase
from framework.database.tenant_database import TenantDatabase, get_tenant_db
from framework.database.tenant_provisioning import TenantProvisioner, provision_tenant_handler

__all__ = [
    # Base classes
    "DatabaseInterface",
    "DatabaseConfig",
    # Data models
    "ConversationData",
    "ConversationRunData",
    "ConversationMarkerData",
    "ConversationPartData",
    "ExecutionMetricData",
    "AttachmentData",
    "PromptBlockData",
    # Connection management
    "get_database",
    "close_database",
    "health_check_database",
    "set_current_tenant",
    "get_current_tenant",
    # Multi-tenant database
    "TenantDatabase",
    "get_tenant_db",
    # Tenant provisioning
    "TenantProvisioner",
    "provision_tenant_handler",
    # Implementations
    "PostgreSQLDatabase",
]
