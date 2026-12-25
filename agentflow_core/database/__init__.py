"""
Database module for AgentFlow.

This module exposes the tenant-scoped PostgreSQL database contracts and helpers.

Use get_database() for the tenant-scoped database instance based on Auth0 request
context (or TENANT env var for workers/scripts). The same cache backs every
caller in the process, so workers and request handlers share one pgbouncer pool
per tenant.
"""

from typing import TYPE_CHECKING, Any

from agentflow_core.database.base import (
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

if TYPE_CHECKING:
    from agentflow_core.database.connection import (
        close_database,
        get_current_tenant,
        get_database,
        health_check_database,
        set_current_tenant,
    )
    from agentflow_core.database.postgresql import PostgreSQLSessionPool
    from agentflow_core.database.tenant_provisioning import TenantProvisioner, provision_tenant_handler


def __getattr__(name: str) -> Any:
    if name in {"close_database", "get_current_tenant", "get_database", "health_check_database", "set_current_tenant"}:
        from agentflow_core.database import (  # noqa: PLC0415  # LAYER-1[public-export]: database records load without connection pools, provisioning or PostgreSQL startup
            connection,
        )

        return getattr(connection, name)
    if name == "PostgreSQLSessionPool":
        from agentflow_core.database.postgresql import (  # noqa: PLC0415  # LAYER-1[public-export]: database records load without connection pools, provisioning or PostgreSQL startup
            PostgreSQLSessionPool,
        )

        return PostgreSQLSessionPool
    if name in {"TenantProvisioner", "provision_tenant_handler"}:
        from agentflow_core.database import (  # noqa: PLC0415  # LAYER-1[public-export]: database records load without connection pools, provisioning or PostgreSQL startup
            tenant_provisioning,
        )

        return getattr(tenant_provisioning, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    # Base classes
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
    "PostgreSQLSessionPool",
]
