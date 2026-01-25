"""
AgentFlow SDK Tool

Provides a simple interface for creating, managing, and using tools.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from framework.logging.enhanced_logger import get_logger
from agentflow.client import Client

logger = get_logger()


@dataclass
class ToolConfig:
    """Tool configuration data."""
    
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
    
    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> "ToolConfig":
        """Create ToolConfig from API response."""
        config = data.get("configuration") or {}
        
        return cls(
            id=data.get("id") or data.get("tool_id", ""),
            name=data.get("name", ""),
            agent_id=data.get("agent_id", ""),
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
        )


class Tool:
    """
    SDK interface for AgentFlow tools.
    
    Provides class methods for creating and retrieving tools,
    and instance methods for updating and executing tools.
    
    Example:
        # Create a new tool
        tool = await Tool.create(
            agent_id="...",
            name="calculator",
            description="Performs calculations",
            function_code="async def calc(x, y): return x + y",
        )
        
        # Get an existing tool
        tool = await Tool.get(agent_id, "calculator")
        
        # Update the tool
        await tool.update(description="Updated description")
        
        # Execute the tool (dry run)
        result = await tool.execute({"x": 5, "y": 3})
        
        # Delete the tool
        await tool.delete()
    """
    
    def __init__(self, config: ToolConfig, client: Client | None = None):
        """
        Initialize a Tool instance.
        
        Args:
            config: Tool configuration
            client: HTTP client (uses global client if not provided)
        """
        self.config = config
        self._client = client or Client.get_instance()
    
    @property
    def id(self) -> str:
        """Tool ID."""
        return self.config.id
    
    @property
    def name(self) -> str:
        """Tool name."""
        return self.config.name
    
    @property
    def agent_id(self) -> str:
        """Agent ID this tool belongs to."""
        return self.config.agent_id
    
    @property
    def description(self) -> str | None:
        """Tool description."""
        return self.config.description
    
    @property
    def function_code(self) -> str | None:
        """Tool function code."""
        return self.config.function_code
    
    # === Class Methods for Tool Management ===
    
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
        examples: list[dict[str, Any]] | None = None,
        require_approval: bool = False,
        secure_execution: bool = True,
        execution_timeout: float | None = None,
        client: Client | None = None,
    ) -> "Tool":
        """
        Create a new tool.
        
        Args:
            agent_id: ID of the agent to register the tool with
            name: Tool name
            description: Tool description
            function_code: Python function code for the tool
            tags: Tags for categorization
            group: Group for organization
            icon: Icon identifier
            icon_type: Icon type (heroicon, custom, etc.)
            icon_color: Icon color
            args_schema: JSON schema for tool arguments
            param_descriptions: Descriptions for each parameter
            examples: Usage examples
            require_approval: Whether tool requires approval before execution
            secure_execution: Whether to run in sandbox
            execution_timeout: Timeout in seconds
            client: HTTP client (uses global client if not provided)
            
        Returns:
            Created Tool instance
        """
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
            "examples": examples,
            "require_approval": require_approval,
            "secure_execution": secure_execution,
            "execution_timeout": execution_timeout,
        }
        
        # Remove None values
        payload = {k: v for k, v in payload.items() if v is not None}
        
        response = await client.post(f"/agent/{agent_id}/tools", payload)
        
        # Build config from response
        config = ToolConfig(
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
        )
        
        logger.info(f"Created tool '{name}' for agent {agent_id}")
        return cls(config, client)
    
    @classmethod
    async def get(
        cls,
        agent_id: str,
        tool_identifier: str,
        client: Client | None = None,
    ) -> "Tool":
        """
        Get an existing tool by ID or name.
        
        Args:
            agent_id: Agent ID
            tool_identifier: Tool ID or name
            client: HTTP client (uses global client if not provided)
            
        Returns:
            Tool instance
        """
        client = client or Client.get_instance()
        
        response = await client.get(f"/agent/{agent_id}/tools/{tool_identifier}")
        config = ToolConfig.from_api_response(response)
        config.agent_id = agent_id  # Ensure agent_id is set
        
        return cls(config, client)
    
    @classmethod
    async def list(
        cls,
        agent_id: str,
        client: Client | None = None,
    ) -> list["Tool"]:
        """
        List all tools for a specific agent.
        
        Args:
            agent_id: Agent ID
            client: HTTP client (uses global client if not provided)
            
        Returns:
            List of Tool instances
        """
        client = client or Client.get_instance()
        
        response = await client.get(f"/agent/{agent_id}/tools")
        
        tools = []
        for tool_data in response:
            config = ToolConfig.from_api_response(tool_data)
            config.agent_id = agent_id
            tools.append(cls(config, client))
        
        return tools
    
    @classmethod
    async def list_all(
        cls,
        client: Client | None = None,
    ) -> list["Tool"]:
        """
        List ALL tools across all agents.
        
        This returns tools from the global registry, including system tools.
        
        Args:
            client: HTTP client (uses global client if not provided)
            
        Returns:
            List of Tool instances
        """
        client = client or Client.get_instance()
        
        response = await client.get("/tools")
        
        tools = []
        for tool_data in response:
            config = ToolConfig(
                id=tool_data.get("id", ""),
                name=tool_data.get("name", ""),
                agent_id=tool_data.get("agent_id") or tool_data.get("agent_name", ""),
                description=tool_data.get("description"),
                tags=tool_data.get("tags", []),
                group=tool_data.get("group"),
                icon=tool_data.get("icon"),
                icon_type=tool_data.get("icon_type"),
                icon_color=tool_data.get("icon_color"),
                is_system_tool=True,  # Global tools are system tools
            )
            tools.append(cls(config, client))
        
        return tools
    
    # === Instance Methods ===
    
    async def update(
        self,
        description: str | None = None,
        function_code: str | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        require_approval: bool | None = None,
    ) -> "Tool":
        """
        Update the tool configuration.
        
        Note: Tool updates are limited to certain fields.
        For approval settings, use set_approval().
        
        Returns:
            Updated Tool instance (self)
        """
        # Update approval if specified
        if require_approval is not None:
            await self.set_approval(require_approval)
        
        # For other updates, we'd need a PATCH endpoint
        # Currently the API only supports approval updates
        if description:
            self.config.description = description
        if function_code:
            self.config.function_code = function_code
        if tags:
            self.config.tags = tags
        if group:
            self.config.group = group
        if icon:
            self.config.icon = icon
        if icon_color:
            self.config.icon_color = icon_color
        
        logger.info(f"Updated tool '{self.name}'")
        return self
    
    async def set_approval(self, enabled: bool, timeout: int = 300) -> "Tool":
        """
        Enable or disable approval requirement for this tool.
        
        Args:
            enabled: Whether approval is required
            timeout: Approval timeout in seconds
            
        Returns:
            Updated Tool instance (self)
        """
        await self._client.put(
            f"/agent/{self.agent_id}/tools/{self.name}/approval",
            {"enabled": enabled, "timeout": timeout}
        )
        
        self.config.require_approval = enabled
        logger.info(f"Set approval={enabled} for tool '{self.name}'")
        return self
    
    async def execute(self, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        Execute the tool in dry-run mode (sandbox).
        
        Args:
            arguments: Arguments to pass to the tool function
            
        Returns:
            Execution result
        """
        if not self.function_code:
            raise ValueError(f"Tool '{self.name}' has no function code to execute")
        
        response = await self._client.post(
            f"/agent/{self.agent_id}/tools/dry-run",
            {
                "function_code": self.function_code,
                "arguments": arguments or {},
            }
        )
        
        return response
    
    async def delete(self) -> bool:
        """
        Delete the tool.
        
        Returns:
            True if deleted successfully
        """
        await self._client.delete(f"/agent/{self.agent_id}/tools/{self.name}")
        logger.info(f"Deleted tool '{self.name}'")
        return True
    
    def __repr__(self) -> str:
        return f"Tool(id='{self.id}', name='{self.name}', agent_id='{self.agent_id}')"
    
    def __str__(self) -> str:
        return f"Tool: {self.name} ({self.agent_id})"

