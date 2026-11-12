"""
Database module for AgentFlow.

This module exposes the tenant-scoped PostgreSQL database contracts and helpers.

Use get_database() for the tenant-scoped database instance based on Auth0 request
context (or TENANT env var for workers/scripts). The same cache backs every
caller in the process, so workers and request handlers share one pgbouncer pool
per tenant.
"""

from framework.database.base import (
    AttachmentData,
    ConversationData,
    ConversationMarkerData,
    ConversationPartData,
    ConversationRunData,
    DatabaseConfig,
    ExecutionMetricData,
    PromptBlockData,
    PromptBlockDefinition,
)
from framework.database.connection import (
    close_database,
    get_current_tenant,
    get_database,
    health_check_database,
    set_current_tenant,
)
from framework.database.postgresql import PostgreSQLDatabase
from framework.database.tenant_provisioning import TenantProvisioner, provision_tenant_handler

DatabaseInterface = PostgreSQLDatabase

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
    "PromptBlockDefinition",
    # Connection management
    "get_database",
    "close_database",
    "health_check_database",
    "set_current_tenant",
    "get_current_tenant",
    # Tenant provisioning
    "TenantProvisioner",
    "provision_tenant_handler",
    # Implementations
    "PostgreSQLDatabase",
]
