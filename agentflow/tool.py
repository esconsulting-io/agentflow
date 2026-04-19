"""
AgentFlow SDK Tool — create / list / execute tools attached to an agent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class Tool:
    """SDK handle for an AgentFlow tool.

    Example:
        tool = await Tool.create(
            agent_id="...",
            name="calculator",
            description="Performs calculations",
            function_code="async def calc(x, y): return x + y",
        )
        result = await tool.execute({"x": 5, "y": 3})
        await tool.delete()
    """

    id: str
    name: str
    agent_id: str
    description: str | None = None
    function_code: str | None = None
    tags: list[str] = field(default_factory=list)
    group: str | None = None
    icon: str | None = None
    icon_type: str | None = None
    icon_color: str | None = None
    is_system_tool: bool = False
    tool_type: str = "custom"
    require_approval: bool = False
    is_active: bool = True
    configuration: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    _client: Client | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_api(cls, data: dict[str, Any], agent_id: str, client: Client) -> Tool:
        config = data.get("configuration") or {}
        return cls(
            id=data.get("id") or data.get("tool_id", ""),
            name=data.get("name", ""),
            agent_id=data.get("agent_id") or agent_id,
            description=data.get("description"),
            function_code=data.get("function_code"),
            tags=config.get("tags") or data.get("tags", []),
            group=config.get("group") or data.get("group"),
            icon=config.get("icon") or data.get("icon"),
            icon_type=config.get("icon_type") or data.get("icon_type"),
            icon_color=config.get("icon_color") or data.get("icon_color"),
            is_system_tool=data.get("is_system_tool", False),
            tool_type=data.get("tool_type", "custom"),
            require_approval=config.get("approval_config", {}).get("enabled", False),
            is_active=data.get("is_active", True),
            configuration=config,
            metadata=data.get("metadata") or {},
            _client=client,
        )

    @property
    def client(self) -> Client:
        return self._client or Client.get_instance()

    @classmethod
    async def create(
        cls,
        agent_id: str,
        name: str,
        description: str | None = None,
        function_code: str | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        args_schema: dict[str, Any] | None = None,
        param_descriptions: dict[str, str] | None = None,
        require_approval: bool = False,
        secure_execution: bool = True,
        execution_timeout: float | None = None,
        client: Client | None = None,
    ) -> Tool:
        """Create a new tool on the given agent."""
        client = client or Client.get_instance()
        payload = {
            "name": name,
            "description": description or f"Tool: {name}",
            "function_code": function_code,
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_type": icon_type,
            "icon_color": icon_color,
            "args_schema": args_schema,
            "param_descriptions": param_descriptions,
            "require_approval": require_approval,
            "secure_execution": secure_execution,
            "execution_timeout": execution_timeout,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        response = await client.post(f"/agent/{agent_id}/tools", payload)
        logger.info(f"Created tool '{name}' for agent {agent_id}")
        return cls(
            id=response.get("tool_id", ""),
            name=name,
            agent_id=agent_id,
            description=description,
            function_code=function_code,
            tags=tags or [],
            group=group,
            icon=icon,
            icon_type=icon_type,
            icon_color=icon_color,
            require_approval=require_approval,
            _client=client,
        )

    @classmethod
    async def get(cls, agent_id: str, tool_identifier: str, client: Client | None = None) -> Tool:
        """Get an existing tool by ID or name."""
        client = client or Client.get_instance()
        response = await client.get(f"/agent/{agent_id}/tools/{tool_identifier}")
        return cls._from_api(response, agent_id, client)

    @classmethod
    async def list(cls, agent_id: str, client: Client | None = None) -> list[Tool]:
        """List all tools for a specific agent."""
        client = client or Client.get_instance()
        response = await client.get(f"/agent/{agent_id}/tools")
        return [cls._from_api(t, agent_id, client) for t in response]

    async def set_approval(self, enabled: bool, timeout: int = 300) -> Tool:
        """Enable or disable the approval requirement for this tool."""
        await self.client.put(
            f"/agent/{self.agent_id}/tools/{self.name}/approval",
            {"enabled": enabled, "timeout_seconds": timeout},
        )
        self.require_approval = enabled
        return self

    async def execute(self, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute the tool in dry-run mode (sandbox)."""
        if not self.function_code:
            raise ValueError(f"Tool '{self.name}' has no function code to execute")
        return await self.client.post(
            f"/agent/{self.agent_id}/tools/dry-run",
            {"function_code": self.function_code, "arguments": arguments or {}},
        )

    async def delete(self) -> bool:
        """Delete the tool."""
        await self.client.delete(f"/agent/{self.agent_id}/tools/{self.name}")
        return True
