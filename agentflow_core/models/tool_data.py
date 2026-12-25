"""Persisted tool definition shared by assignment snapshots and runtime construction."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agentflow_core.mcp_contract import parse_mcp_tool_configuration
from agentflow_core.tool_catalog import (
    CUSTOM_TOOL_SOURCE,
    MCP_SERVER_TOOL_SOURCE,
    ToolSource,
    validate_tool_source,
)
from agentflow_core.utils.datetime_utils import utc_now_aware


@dataclass
class ToolData:
    """Persistence row for a tool. Agent assignments live in ``agent_tools``."""

    id: str
    name: str
    description: str | None
    function_code: str | None
    configuration: dict[str, Any] = field(default_factory=dict)
    created_by_user_id: str | None = None  # Auth0 user ID
    source: ToolSource = CUSTOM_TOOL_SOURCE
    created_at: datetime | None = None
    updated_at: datetime | None = None
    available: bool = True
    # Shared with the workspace; a private tool is seen and assigned only by its creator and tenant admins.
    is_public: bool = field(kw_only=True)
    archived_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.source = validate_tool_source(self.source)
        # Stored rows may carry `icon_type`; it is discarded.
        if "icon_type" in self.configuration:
            self.configuration = {key: value for key, value in self.configuration.items() if key != "icon_type"}
        if self.created_at is None:
            self.created_at = utc_now_aware()
        if self.updated_at is None:
            self.updated_at = utc_now_aware()

    @property
    def runtime_available(self) -> bool:
        if self.source != MCP_SERVER_TOOL_SOURCE:
            return True
        return parse_mcp_tool_configuration(self.configuration).catalog_status == "active"
