"""
AgentFlow SDK Agent

Provides a simple interface for creating, managing, and running agents.
"""

from __future__ import annotations

import inspect
import json
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar, get_type_hints

import httpx

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

if TYPE_CHECKING:
    from agentflow.tool import Tool

T = TypeVar("T")
logger = get_logger()


@dataclass
class AgentConfig:
    """Agent configuration data."""

    id: str
    name: str
    description: str | None = None
    system_prompt: str | None = None
    icon: str | None = None
    icon_type: str = "heroicon"
    is_system_agent: bool = False  # Derived from implementation_type for backwards compat
    implementation_type: str = "user"  # 'system' or 'user'
    enable_planning: bool = False
    enable_reflection: bool = False
    enable_retrieval: bool = False
    llm_config: dict[str, Any] = field(default_factory=dict)
    knowledge_bases: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> AgentConfig:
        """Create AgentConfig from API response."""
        impl_type = data.get("implementation_type", "user")
        return cls(
            id=data.get("id") or data.get("agent_id", ""),
            name=data.get("name", ""),
            description=data.get("description"),
            system_prompt=data.get("system_prompt"),
            icon=data.get("icon"),
            icon_type=data.get("icon_type", "heroicon"),
            is_system_agent=impl_type == "system",  # Derived from implementation_type
            implementation_type=impl_type,
            enable_planning=data.get("enable_planning", False),
            enable_reflection=data.get("enable_reflection", False),
            enable_retrieval=data.get("enable_retrieval", False),
            llm_config=data.get("llm_config") or {},
            knowledge_bases=data.get("knowledge_bases") or [],
            metadata=data.get("metadata") or {},
        )


class _PromptResource:
    """Namespace for prompt configuration operations on an agent.

    Usage:
        agent = await Agent.get("MainAgent")
        blocks = await agent.prompts.list_blocks()
        config = await agent.prompts.get_config()
        await agent.prompts.save(block_ids=["role", "communication"], custom_instructions="Be concise.")
        await agent.prompts.reset()
    """

    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    @property
    def _client(self):
        return self._agent._client

    @property
    def _agent_id(self) -> str:
        return self._agent.id

    async def list_blocks(self) -> list[dict[str, Any]]:
        """List available prompt blocks for this agent."""
        response = await self._client.get(f"/agent/{self._agent_id}/prompts/blocks")
        return response.get("blocks", [])

    async def get_config(self) -> dict[str, Any]:
        """Get the current prompt configuration."""
        return await self._client.get(f"/agent/{self._agent_id}/prompts/config")

    async def save(
        self,
        block_ids: list[str],
        *,
        custom_instructions: str | None = None,
    ) -> dict[str, Any]:
        """Save a prompt configuration.

        Args:
            block_ids: Ordered list of block IDs to include
            custom_instructions: Custom instructions to append
        """
        payload: dict[str, Any] = {"block_ids": block_ids}
        if custom_instructions is not None:
            payload["custom_instructions"] = custom_instructions
        return await self._client.post(f"/agent/{self._agent_id}/prompts/config", payload)

    async def preview(
        self,
        block_ids: list[str],
        *,
        custom_instructions: str | None = None,
    ) -> dict[str, Any]:
        """Preview the assembled prompt without saving.

        Args:
            block_ids: Ordered list of block IDs to include
            custom_instructions: Custom instructions to append
        """
        payload: dict[str, Any] = {"block_ids": block_ids}
        if custom_instructions is not None:
            payload["custom_instructions"] = custom_instructions
        return await self._client.post(f"/agent/{self._agent_id}/prompts/preview", payload)

    async def reset(self) -> dict[str, Any]:
        """Reset prompt configuration to agent defaults."""
        return await self._client.delete(f"/agent/{self._agent_id}/prompts/config")


class Agent:
    """
    SDK interface for AgentFlow agents.

    Provides class methods for creating and retrieving agents,
    and instance methods for updating and running agents.

    Example:
        # Get an existing agent
        agent = await Agent.get("MeetingsAgent")

        # Create a new sub-agent under an existing parent (the server has no
        # top-level POST /agents endpoint, so every Agent.create() is a
        # sub-agent of an existing agent — typically MainAgent)
        main = await Agent.get("MainAgent")
        agent = await Agent.create(
            name="MyAgent",
            parent_agent_id=main.id,
            description="A helpful assistant",
            system_prompt="You are a helpful assistant...",
        )

        # Update the agent
        await agent.update(system_prompt="New prompt...")

        # Run the agent
        response = await agent.run("Hello!")
    """

    def __init__(self, config: AgentConfig, client: Client | None = None):
        """
        Initialize an Agent instance.

        Args:
            config: Agent configuration
            client: HTTP client (uses global client if not provided)
        """
        self.config = config
        self._client = client or Client.get_instance()
        self.prompts = _PromptResource(self)

    @property
    def id(self) -> str:
        """Agent ID."""
        return self.config.id

    @property
    def name(self) -> str:
        """Agent name."""
        return self.config.name

    @property
    def system_prompt(self) -> str | None:
        """Agent system prompt."""
        return self.config.system_prompt

    @system_prompt.setter
    def system_prompt(self, value: str) -> None:
        """Set system prompt (local only - call update() to persist)."""
        self.config.system_prompt = value

    @property
    def description(self) -> str | None:
        """Agent description."""
        return self.config.description

    # === Class Methods for Agent Management ===

    @classmethod
    async def create(
        cls,
        name: str,
        parent_agent_id: str,
        description: str,
        system_prompt: str | None = None,
        icon: str | None = None,
        enable_planning: bool = False,
        enable_reflection: bool = False,
        enable_retrieval: bool = False,
        llm_config: dict[str, Any] | None = None,
        knowledge_bases: list[dict[str, Any]] | None = None,
        client: Client | None = None,
    ) -> Agent:
        """
        Create a new sub-agent under an existing parent agent.

        The server does not expose a top-level agent creation endpoint; every
        agent created via the SDK is a sub-agent of an existing one
        (typically ``MainAgent``). Resolve the parent's id with
        ``Agent.get("MainAgent")`` and pass ``parent.id`` here.

        Args:
            name: Agent name
            parent_agent_id: Parent agent ID — required, since the server only
                exposes ``POST /agent/{parent_id}/subagents`` for creation.
            description: Sub-agent description (server requires non-empty).
            system_prompt: System prompt for the agent
            icon: Icon identifier
            enable_planning: Enable planning capability
            enable_reflection: Enable reflection capability
            enable_retrieval: Enable retrieval capability
            llm_config: LLM configuration
            knowledge_bases: Knowledge base configurations
            client: HTTP client (uses global client if not provided)

        Returns:
            Created Agent instance
        """
        client = client or Client.get_instance()

        payload: dict[str, Any] = {
            "name": name,
            "description": description,
            "system_prompt": system_prompt,
            "icon": icon,
            "enable_planning": enable_planning,
            "enable_reflection": enable_reflection,
            "enable_retrieval": enable_retrieval,
        }
        if llm_config:
            payload["llm_config"] = llm_config
        if knowledge_bases:
            payload["knowledge_bases"] = knowledge_bases

        response = await client.post(f"/agent/{parent_agent_id}/subagents", payload)
        config = AgentConfig.from_api_response(response)

        logger.info(f"Created agent '{name}' (ID: {config.id})")
        return cls(config, client)

    @classmethod
    async def get(
        cls,
        agent_id_or_name: str,
        client: Client | None = None,
    ) -> Agent:
        """
        Get an existing agent by ID or name.

        Args:
            agent_id_or_name: Agent ID or name
            client: HTTP client (uses global client if not provided)

        Returns:
            Agent instance
        """
        client = client or Client.get_instance()

        # Try lookup by ID first. Only a 404 falls through to a name search;
        # everything else (auth, server error, malformed payload) propagates
        # so the caller sees the real failure instead of a misleading
        # "not found".
        try:
            response = await client.get(f"/agent/{agent_id_or_name}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
        else:
            return cls(AgentConfig.from_api_response(response), client)

        # Name search via the list endpoint (singular /agent/ prefix).
        for agent_data in await client.get("/agent/"):
            if agent_data.get("name") == agent_id_or_name:
                return cls(AgentConfig.from_api_response(agent_data), client)

        raise ValueError(f"Agent not found: {agent_id_or_name}")

    @classmethod
    async def list(
        cls,
        limit: int = 50,
        offset: int = 0,
        client: Client | None = None,
    ) -> list[Agent]:
        """
        List all agents.

        Args:
            limit: Maximum number of agents to return
            offset: Offset for pagination
            client: HTTP client (uses global client if not provided)

        Returns:
            List of Agent instances
        """
        client = client or Client.get_instance()

        # Server route is GET /agent/ (singular prefix), returns a list of
        # AgentInfo objects directly. Pagination is currently client-side.
        agents_list = await client.get("/agent/", params={"limit": limit, "offset": offset})

        return [cls(AgentConfig.from_api_response(a), client) for a in agents_list]

    # === Instance Methods ===

    async def update(
        self,
        name: str | None = None,
        system_prompt: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        enable_planning: bool | None = None,
        enable_reflection: bool | None = None,
        enable_retrieval: bool | None = None,
        llm_config: dict[str, Any] | None = None,
        knowledge_bases: list[dict[str, Any]] | None = None,
    ) -> Agent:
        """
        Update the agent configuration.

        Args:
            name: New agent name
            system_prompt: New system prompt
            description: New description
            icon: New icon
            enable_planning: Enable/disable planning
            enable_reflection: Enable/disable reflection
            enable_retrieval: Enable/disable retrieval
            llm_config: New LLM configuration
            knowledge_bases: New knowledge base configurations

        Returns:
            Updated Agent instance (self)
        """
        # Build update payload with only provided fields
        payload: dict[str, Any] = {}

        if name is not None:
            payload["name"] = name
        if system_prompt is not None:
            payload["system_prompt"] = system_prompt
        if description is not None:
            payload["description"] = description
        if icon is not None:
            payload["icon"] = icon
        if enable_planning is not None:
            payload["enable_planning"] = enable_planning
        if enable_reflection is not None:
            payload["enable_reflection"] = enable_reflection
        if enable_retrieval is not None:
            payload["enable_retrieval"] = enable_retrieval
        if llm_config is not None:
            payload["llm_config"] = llm_config
        if knowledge_bases is not None:
            payload["knowledge_bases"] = knowledge_bases

        if not payload:
            logger.warning("No fields provided for update")
            return self

        # Server route is PATCH /agent/{id}/config (singular prefix from
        # management router); the SDK previously sent /agents/ which 404s.
        response = await self._client.patch(f"/agent/{self.id}/config", payload)
        self.config = AgentConfig.from_api_response(response)

        logger.info(f"Updated agent '{self.name}' (ID: {self.id})")
        return self

    async def save(self) -> Agent:
        """
        Save the current agent configuration to the database.

        This persists any local changes made to the agent's properties.

        Returns:
            Updated Agent instance (self)
        """
        return await self.update(
            name=self.config.name,
            system_prompt=self.config.system_prompt,
            description=self.config.description,
            icon=self.config.icon,
            enable_planning=self.config.enable_planning,
            enable_reflection=self.config.enable_reflection,
            enable_retrieval=self.config.enable_retrieval,
            llm_config=self.config.llm_config,
            knowledge_bases=self.config.knowledge_bases,
        )

    async def delete(self) -> bool:
        """
        Delete the agent.

        Returns:
            True if deleted successfully
        """
        await self._client.delete(f"/agent/{self.id}")
        logger.info(f"Deleted agent '{self.name}' (ID: {self.id})")
        return True

    # === Tool Management ===

    async def register_tool(
        self,
        func_or_name: Callable | str,
        description: str | None = None,
        function_code: str | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        require_approval: bool = False,
        **kwargs,
    ) -> Tool:
        """
        Register a new tool with this agent.

        Can accept either a function directly or explicit parameters.

        Args:
            func_or_name: Either a callable function or the tool name (str)
            description: Tool description (inferred from docstring if function provided)
            function_code: Python function code (inferred from function if provided)
            tags: Tags for categorization
            group: Group for organization
            icon: Icon identifier
            icon_color: Icon color
            require_approval: Whether tool requires approval
            **kwargs: Additional tool parameters

        Returns:
            Created Tool instance

        Example:
            # Option 1: Pass a function directly (recommended)
            async def calculate(x: int, y: int) -> int:
                '''Add two numbers together.'''
                return x + y

            tool = await agent.register_tool(calculate)

            # Option 2: Pass explicit parameters
            tool = await agent.register_tool(
                name="calculate",
                description="Add two numbers",
                function_code="async def calculate(x, y): return x + y",
            )
        """
        from agentflow.tool import Tool

        # If a function is passed, extract metadata from it
        if callable(func_or_name):
            func = func_or_name
            name = func.__name__

            # Get description from docstring
            if description is None and func.__doc__:
                description = func.__doc__.strip()

            # Get function source code
            if function_code is None:
                try:
                    function_code = inspect.getsource(func)
                except (OSError, TypeError):
                    # Can't get source (e.g., built-in or lambda)
                    # Fall back to a simple wrapper
                    sig = inspect.signature(func)
                    params = ", ".join(sig.parameters.keys())
                    function_code = f"async def {name}({params}): pass  # Source unavailable"
        else:
            name = func_or_name

        return await Tool.create(
            agent_id=self.id,
            name=name,
            description=description,
            function_code=function_code,
            tags=tags,
            group=group,
            icon=icon,
            icon_color=icon_color,
            require_approval=require_approval,
            client=self._client,
            **kwargs,
        )

    async def get_tool(self, tool_identifier: str) -> Tool:
        """
        Get a tool registered with this agent.

        Args:
            tool_identifier: Tool ID or name

        Returns:
            Tool instance
        """
        from agentflow.tool import Tool

        return await Tool.get(self.id, tool_identifier, client=self._client)

    async def list_tools(self) -> list[Tool]:
        """
        List all tools registered with this agent.

        Returns:
            List of Tool instances
        """
        from agentflow.tool import Tool

        return await Tool.list(self.id, client=self._client)

    async def unregister_tool(self, tool_identifier: str) -> bool:
        """
        Unregister a tool from this agent.

        Args:
            tool_identifier: Tool ID or name

        Returns:
            True if unregistered successfully
        """
        await self._client.delete(f"/agent/{self.id}/tools/{tool_identifier}")
        logger.info(f"Unregistered tool '{tool_identifier}' from agent '{self.name}'")
        return True

    # === Sub-Agent Management ===

    async def create_sub_agent(
        self,
        name: str,
        description: str,
        system_prompt: str | None = None,
        icon: str | None = None,
        enable_planning: bool = False,
        enable_reflection: bool = False,
        enable_retrieval: bool = False,
        llm_config: dict[str, Any] | None = None,
        knowledge_bases: list[dict[str, Any]] | None = None,
    ) -> Agent:
        """
        Create a sub-agent under this agent.

        Args:
            name: Sub-agent name
            description: Description (server requires non-empty)
            system_prompt: System prompt
            icon: Icon identifier
            enable_planning: Enable planning capability
            enable_reflection: Enable reflection capability
            enable_retrieval: Enable retrieval capability
            llm_config: LLM configuration
            knowledge_bases: Knowledge base configurations

        Returns:
            Created Agent instance (the sub-agent)
        """
        return await Agent.create(
            name=name,
            parent_agent_id=self.id,
            description=description,
            system_prompt=system_prompt,
            icon=icon,
            enable_planning=enable_planning,
            enable_reflection=enable_reflection,
            enable_retrieval=enable_retrieval,
            llm_config=llm_config,
            knowledge_bases=knowledge_bases,
            client=self._client,
        )

    async def list_sub_agents(self) -> list[Agent]:
        """
        List all sub-agents under this agent.

        Returns:
            List of Agent instances (sub-agents)
        """
        response = await self._client.get(f"/agent/{self.id}/subagents")

        sub_agents = []
        for data in response:
            config = AgentConfig.from_api_response(data)
            sub_agents.append(Agent(config, self._client))

        return sub_agents

    # === Knowledge Base Management ===

    async def register_knowledge_base(
        self,
        kb_or_name: Any,  # KnowledgeBase | str
    ) -> Agent:
        """
        Register a knowledge base with this agent.

        Args:
            kb_or_name: KnowledgeBase instance or knowledge base name/ID

        Returns:
            Updated Agent instance (self)

        Example:
            # Register by name
            await agent.register_knowledge_base("Company Docs")

            # Register a KnowledgeBase instance
            kb = await af.KnowledgeBase.get("Company Docs")
            await agent.register_knowledge_base(kb)
        """
        # Get the KB name
        kb_name = kb_or_name.name if hasattr(kb_or_name, "name") else str(kb_or_name)

        # Get current knowledge bases and add the new one
        current_kbs = list(self.config.knowledge_bases)

        # Check if already registered
        existing_names = [kb.get("name") if isinstance(kb, dict) else kb for kb in current_kbs]
        if kb_name in existing_names:
            logger.info(f"Knowledge base '{kb_name}' already registered with agent '{self.name}'")
            return self

        # Add the new KB
        current_kbs.append({"name": kb_name})

        # Update the agent
        await self.update(knowledge_bases=current_kbs, enable_retrieval=True)

        logger.info(f"Registered knowledge base '{kb_name}' with agent '{self.name}'")
        return self

    async def unregister_knowledge_base(
        self,
        kb_or_name: Any,  # KnowledgeBase | str
    ) -> Agent:
        """
        Unregister a knowledge base from this agent.

        Args:
            kb_or_name: KnowledgeBase instance or knowledge base name/ID

        Returns:
            Updated Agent instance (self)
        """
        # Get the KB name
        kb_name = kb_or_name.name if hasattr(kb_or_name, "name") else str(kb_or_name)

        # Remove from current knowledge bases
        current_kbs = list(self.config.knowledge_bases)
        updated_kbs = [kb for kb in current_kbs if (kb.get("name") if isinstance(kb, dict) else kb) != kb_name]

        if len(updated_kbs) == len(current_kbs):
            logger.warning(f"Knowledge base '{kb_name}' not found on agent '{self.name}'")
            return self

        # Update the agent
        await self.update(knowledge_bases=updated_kbs)

        # Disable retrieval if no KBs left
        if not updated_kbs:
            await self.update(enable_retrieval=False)

        logger.info(f"Unregistered knowledge base '{kb_name}' from agent '{self.name}'")
        return self

    async def list_knowledge_bases(self) -> list[Any]:  # list[KnowledgeBase]
        """
        List all knowledge bases registered with this agent.

        Returns:
            List of KnowledgeBase instances
        """
        from agentflow.knowledge_base import KBConfig, KnowledgeBase

        response = await self._client.get(f"/agent/{self.id}/kb")

        kbs = response.get("knowledge_bases", [])
        return [KnowledgeBase(KBConfig.from_api_response(kb), self._client) for kb in kbs]

    async def search_knowledge_base(
        self,
        kb_name: str,
        query: str,
        limit: int = 10,
        threshold: float = 0.3,
    ) -> list[dict[str, Any]]:
        """
        Search a specific knowledge base registered with this agent.

        Args:
            kb_name: Name of the knowledge base to search
            query: Search query
            limit: Maximum number of results
            threshold: Similarity threshold

        Returns:
            List of search results
        """
        response = await self._client.post(
            f"/agent/{self.id}/kb/{kb_name}/search",
            {
                "query": query,
                "limit": limit,
                "threshold": threshold,
            },
        )
        return response.get("documents", [])

    # === Execution ===

    async def run(
        self,
        message: str,
        conversation_id: str | None = None,
        stream: bool = False,
        response_model: type[T] | None = None,
        **kwargs,
    ) -> str | T | AsyncGenerator[str, None]:
        """
        Run the agent with a message.

        Args:
            message: User message
            conversation_id: Optional conversation ID for context
            stream: Whether to stream the response
            response_model: Optional Pydantic model for structured output
            **kwargs: Additional parameters for the agent

        Returns:
            Agent response (string, typed model, or async generator if streaming)

        Example:
            # Simple string response
            response = await agent.run("Hello")

            # Typed response with Pydantic
            from pydantic import BaseModel

            class Analysis(BaseModel):
                sentiment: str
                confidence: float

            result = await agent.run(
                "Analyze: I love this product!",
                response_model=Analysis
            )
            print(result.sentiment)  # "positive"
        """
        # The server's BaseAgentRequest requires both conversation_id and
        # message_id. Auto-generate them when the caller doesn't pass one
        # — a fresh conversation_id starts a new conversation, and message_id
        # is per-call by definition.
        message_text = message
        if response_model is not None:
            schema = self._get_json_schema(response_model)
            message_text = (
                f"{message}\n\n"
                f"Respond with valid JSON matching this schema:\n"
                f"```json\n{json.dumps(schema, indent=2)}\n```"
            )

        payload: dict[str, Any] = {
            "message": message_text,
            "conversation_id": conversation_id or str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": stream,
            **kwargs,
        }

        if stream:
            return self._stream_run(payload)

        response = await self._client.post(f"/agent/{self.id}/chat", payload)
        # Server returns {"events": [...]}; concatenate text from delta events.
        response_text = "".join(
            event.get("content", "")
            for event in response.get("events", [])
            if event.get("type") == "delta" and isinstance(event.get("content"), str)
        )

        if response_model is not None:
            return self._parse_response(response_text, response_model)
        return response_text

    def _get_json_schema(self, model: type) -> dict[str, Any]:
        """Get JSON schema from a Pydantic model."""
        try:
            # Pydantic v2
            return model.model_json_schema()
        except AttributeError:
            try:
                # Pydantic v1
                return model.schema()
            except AttributeError:
                # Not a Pydantic model, try to build basic schema
                hints = get_type_hints(model)
                return {
                    "type": "object",
                    "properties": {k: {"type": "string"} for k in hints},
                }

    def _parse_response(self, text: str, model: type[T]) -> T:
        """Parse response text into a Pydantic model."""
        # Try to extract JSON from the response
        json_str = text

        # Handle markdown code blocks
        if "```json" in text:
            start = text.find("```json") + 7
            end = text.find("```", start)
            if end > start:
                json_str = text[start:end].strip()
        elif "```" in text:
            start = text.find("```") + 3
            end = text.find("```", start)
            if end > start:
                json_str = text[start:end].strip()

        try:
            data = json.loads(json_str)
        except json.JSONDecodeError as exc:
            # Try to find JSON object in the text
            import re

            match = re.search(r"\{[^{}]*\}", text, re.DOTALL)
            if match:
                data = json.loads(match.group())
            else:
                raise ValueError(f"Could not parse JSON from response: {text[:200]}") from exc

        try:
            # Pydantic v2
            return model.model_validate(data)
        except AttributeError:
            # Pydantic v1
            return model.parse_obj(data)

    async def _stream_run(self, payload: dict[str, Any]) -> AsyncGenerator[str, None]:
        """Stream agent response, yielding text chunks as they arrive.

        The server emits SSE events with shapes like::

            {"type": "delta", "content": "hello "}
            {"type": "delta", "content": {"final_response": "...", ...}}
            {"type": "tool_call_started", ...}
            {"type": "approval_required", ...}
            {"type": "error", "error_message": "..."}

        Previously this consumer filtered for ``type == "content"``, which the
        server never emits, so it silently dropped every chunk. We now yield
        the text content from delta events, drop the duplicate ``final_response``
        wrap-up event, and raise on error events.
        """
        async for chunk in self._client.stream_post(f"/agent/{self.id}/chat", payload):
            try:
                data = json.loads(chunk)
            except json.JSONDecodeError:
                continue

            event_type = data.get("type")

            if event_type == "error":
                err_msg = data.get("error_message")
                if not err_msg:
                    raise RuntimeError(f"Agent emitted error event without error_message: {data}")
                raise RuntimeError(f"Agent stream error: {err_msg}")

            # Only yield text from delta events. start/end events also carry
            # string content (the input/result respectively); yielding those
            # would echo the user's message and the final result dict back.
            if event_type == "delta":
                content = data.get("content")
                if isinstance(content, str) and content:
                    yield content
                # Dict content on a delta is the final_response wrap-up
                # marker; its text was already streamed via prior deltas.

    async def chat(
        self,
        message: str,
        conversation_id: str | None = None,
        stream: bool = False,
        response_model: type[T] | None = None,
        **kwargs,
    ) -> str | T | AsyncGenerator[str, None]:
        """
        Alias for run(). Chat with the agent.

        Args:
            message: User message
            conversation_id: Optional conversation ID for context
            stream: Whether to stream the response
            response_model: Optional Pydantic model for structured output
            **kwargs: Additional parameters

        Returns:
            Agent response (string, typed model, or async generator)
        """
        return await self.run(message, conversation_id, stream, response_model, **kwargs)

    # === Conversation Management ===

    async def get_conversations(
        self,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """
        Get conversations for this agent.

        Args:
            limit: Maximum number of conversations
            offset: Offset for pagination

        Returns:
            List of conversation data
        """
        response = await self._client.get(
            "/api/conversations", params={"agent_id": self.id, "limit": limit, "offset": offset}
        )
        return response.get("conversations", [])

    async def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        """
        Get a specific conversation with full message history.

        Args:
            conversation_id: Conversation ID

        Returns:
            Conversation data with messages
        """
        return await self._client.get(f"/agent/conversations/{conversation_id}")

    async def delete_conversation(self, conversation_id: str) -> bool:
        """
        Delete a conversation.

        Args:
            conversation_id: Conversation ID

        Returns:
            True if deleted
        """
        await self._client.delete(f"/api/conversations/{conversation_id}")
        return True

    # === Prompt Configuration ===

    async def get_prompt_blocks(self) -> list[dict[str, Any]]:
        """List available prompt blocks. Prefer agent.prompts.list_blocks()."""
        return await self.prompts.list_blocks()

    async def get_prompt_config(self) -> dict[str, Any]:
        """Get current prompt config. Prefer agent.prompts.get_config()."""
        return await self.prompts.get_config()

    async def save_prompt_config(
        self,
        block_ids: list[str],
        *,
        custom_instructions: str | None = None,
    ) -> dict[str, Any]:
        """Save prompt config. Prefer agent.prompts.save()."""
        return await self.prompts.save(block_ids, custom_instructions=custom_instructions)

    async def preview_prompt(
        self,
        block_ids: list[str],
        *,
        custom_instructions: str | None = None,
    ) -> dict[str, Any]:
        """Preview prompt. Prefer agent.prompts.preview()."""
        return await self.prompts.preview(block_ids, custom_instructions=custom_instructions)

    async def reset_prompt_config(self) -> dict[str, Any]:
        """Reset prompt config. Prefer agent.prompts.reset()."""
        return await self.prompts.reset()

    # === Context Blocks ===

    async def list_context_blocks(self) -> list[dict[str, Any]]:
        """
        List registered context blocks for this agent.

        Returns:
            List of context block metadata (name, agents)
        """
        return await self._client.get(f"/agent/{self.id}/context/blocks")

    async def build_context(self) -> dict[str, str]:
        """
        Build all context blocks and return rendered content.

        Runs all registered context blocks for this agent in parallel
        and returns the rendered text for each.

        Returns:
            Dict mapping block name to rendered content string
        """
        response = await self._client.post(f"/agent/{self.id}/context/blocks/build")
        return response.get("blocks", {})

    async def warm_context(self) -> dict[str, Any]:
        """
        Pre-warm context blocks for faster first message.

        Caches context block results so the first chat message
        doesn't incur the latency of building all blocks.

        Returns:
            Status dict
        """
        return await self._client.post("/agent/context/warm")

    # === Skills ===

    async def list_skills(self) -> list[dict[str, Any]]:
        """
        List skills assigned to this agent.

        Returns:
            List of skill metadata (name, description, agents)
        """
        return await self._client.get(f"/agent/{self.id}/skills")

    def __repr__(self) -> str:
        return f"Agent(id='{self.id}', name='{self.name}')"

    def __str__(self) -> str:
        return f"Agent: {self.name} ({self.id})"


# Convenience alias for SubAgent (same class, different mental model)
SubAgent = Agent
