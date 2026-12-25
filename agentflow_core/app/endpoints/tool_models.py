"""Integration readiness fields on Core tool catalog responses."""

from typing import Literal

from pydantic import BaseModel, Field


class ToolIntegrationDependencyFieldAvailabilityInfo(BaseModel):
    """Non-secret configuration state for one integration credential field."""

    field_id: str
    required: bool
    configured: bool
    source: Literal["tenant", "platform", "default", "shared", "none"]


class ToolIntegrationDependencyAvailabilityInfo(BaseModel):
    """Non-secret availability state for one tool integration dependency."""

    provider_id: str | None
    display_name: str | None = Field(
        description=(
            "The integration's display name; null for a capability dependency (provider_id null) and for a custom "
            "API reference this workspace does not define."
        )
    )
    required: bool
    visibility: Literal["catalog", "runtime"]
    configured: bool
    available: bool
    source: Literal["tenant", "platform", "default", "shared", "mixed", "none"]
    missing_fields: list[str] = Field(default_factory=list)
    missing_capabilities: list[str] = Field(default_factory=list)
    fields: list[ToolIntegrationDependencyFieldAvailabilityInfo] = Field(default_factory=list)
    capability: str | None = None
    reason_code: str | None = None
    reason: str | None = None


class ToolIntegrationAvailabilityInfo(BaseModel):
    """Non-secret availability state for a tool's catalog-visible integration dependencies."""

    tool_name: str
    available: bool
    missing_required_provider_ids: list[str] = Field(default_factory=list)
    dependencies: list[ToolIntegrationDependencyAvailabilityInfo] = Field(default_factory=list)
