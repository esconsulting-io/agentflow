"""Response fields every agent resource catalog type shares (``API-STANDARD.md`` §5).

Each type's summary model subclasses ``CatalogResourceBase`` and adds its own fields; a type with revisions or
creation scopes adds ``revision: int`` and ``owner_scope: ScopeRef | None`` under those names.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ResourceAgentRef(BaseModel):
    """An agent a resource is assigned to."""

    id: str
    name: str


class CatalogResourceBase(BaseModel):
    id: str = Field(description="Canonical id: the row UUID, or the stable slug of a code-defined resource.")
    name: str
    description: str
    source: Literal["system", "custom"] = Field(description="Shipped with the platform, or created by the tenant.")
    available: bool = Field(
        description="Whether the resource is available in this workspace: assignable and used in runs."
    )
    editable: bool = Field(description="Whether the caller may change the resource definition.")
    default_for_new_agent: bool = Field(description="Whether new agents receive the resource by default.")
    agents: list[ResourceAgentRef] = Field(description="Agents the caller can see that the resource is assigned to.")
    created_at: datetime | None = Field(description="Null only for code-defined resources without a stored row.")
    updated_at: datetime | None = Field(description="Null only for code-defined resources without a stored row.")
