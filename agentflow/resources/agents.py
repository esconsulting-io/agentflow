"""`client.agents.*` resource and its sub-resources."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from agentflow.events import Event
from agentflow.models import (
    Agent,
    KBChunk,
    KnowledgeBase,
    RunResult,
    SubAgent,
    Tool,
    ToolDryRunResult,
)
from agentflow.resources._base import AsyncResource
from agentflow.runs import RunOptions

if TYPE_CHECKING:  # pragma: no cover
    from agentflow._client import AsyncAgentFlow


class AsyncAgentToolsResource(AsyncResource):
    """`client.agents.tools.*` — tools registered against a specific agent."""

    async def list(self, agent: str) -> list[Tool]:
        data = await self._transport.get_json(f"/api/v1/agent/{agent}/tools")
        return [Tool.model_validate(item) for item in data]

    async def retrieve(self, agent: str, tool: str) -> Tool:
        data = await self._transport.get_json(f"/api/v1/agent/{agent}/tools/{tool}")
        return Tool.model_validate(data)

    async def create(
        self,
        agent: str,
        *,
        name: str,
        description: str,
        function_code: str,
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
    ) -> Tool:
        """Create a tool, then fetch its full definition.

        The server's create endpoint only echoes IDs; we follow up with `retrieve`
        so the caller gets a complete `Tool`.
        """
        payload: dict[str, Any] = {
            "name": name,
            "description": description,
            "function_code": function_code,
            "require_approval": require_approval,
            "secure_execution": secure_execution,
        }
        if tags is not None:
            payload["tags"] = tags
        if group is not None:
            payload["group"] = group
        if icon is not None:
            payload["icon"] = icon
        if icon_type is not None:
            payload["icon_type"] = icon_type
        if icon_color is not None:
            payload["icon_color"] = icon_color
        if args_schema is not None:
            payload["args_schema"] = args_schema
        if param_descriptions is not None:
            payload["param_descriptions"] = param_descriptions
        if examples is not None:
            payload["examples"] = examples
        if execution_timeout is not None:
            payload["execution_timeout"] = execution_timeout
        response = await self._transport.post_json(f"/api/v1/agent/{agent}/tools", json_body=payload)
        return await self.retrieve(agent, response["tool_id"])

    async def delete(self, agent: str, tool: str) -> None:
        await self._transport.request("DELETE", f"/api/v1/agent/{agent}/tools/{tool}")

    async def set_approval(self, agent: str, tool: str, *, enabled: bool, timeout: int = 300) -> bool:
        """Toggle approval gating for a tool. Returns the new `requires_approval` flag."""
        data = await self._transport.put_json(
            f"/api/v1/agent/{agent}/tools/{tool}/approval",
            json_body={"enabled": enabled, "timeout": timeout},
        )
        return bool(data["requires_approval"])

    async def execute(
        self,
        agent: str,
        *,
        function_code: str,
        arguments: dict[str, Any] | None = None,
    ) -> ToolDryRunResult:
        data = await self._transport.post_json(
            f"/api/v1/agent/{agent}/tools/dry-run",
            json_body={"function_code": function_code, "arguments": arguments or {}},
        )
        return ToolDryRunResult.model_validate(data)


class AsyncAgentSubagentsResource(AsyncResource):
    """`client.agents.subagents.*` — sub-agents of a parent agent."""

    async def list(self, agent: str) -> list[SubAgent]:
        data = await self._transport.get_json(f"/api/v1/agent/{agent}/subagents")
        return [SubAgent.model_validate(item) for item in data]

    async def retrieve(self, agent: str, subagent: str) -> SubAgent:
        data = await self._transport.get_json(f"/api/v1/agent/{agent}/subagents/{subagent}")
        return SubAgent.model_validate(data)

    async def create(
        self,
        agent: str,
        *,
        name: str,
        description: str,
        system_prompt: str | None = None,
        icon: str | None = None,
        enable_planning: bool = False,
        enable_reflection: bool = False,
        llm_config: dict[str, Any] | None = None,
        knowledge_bases: list[dict[str, Any]] | None = None,
    ) -> SubAgent:
        payload: dict[str, Any] = {
            "name": name,
            "description": description,
            "enable_planning": enable_planning,
            "enable_reflection": enable_reflection,
        }
        if system_prompt is not None:
            payload["system_prompt"] = system_prompt
        if icon is not None:
            payload["icon"] = icon
        if llm_config is not None:
            payload["llm_config"] = llm_config
        if knowledge_bases is not None:
            payload["knowledge_bases"] = knowledge_bases
        data = await self._transport.post_json(f"/api/v1/agent/{agent}/subagents", json_body=payload)
        return SubAgent.model_validate(data)

    async def update(
        self,
        agent: str,
        subagent: str,
        **fields: Any,
    ) -> SubAgent:
        if not fields:
            raise ValueError("No fields supplied to update")
        data = await self._transport.patch_json(
            f"/api/v1/agent/{agent}/subagents/{subagent}",
            json_body=fields,
        )
        return SubAgent.model_validate(data)

    async def delete(self, agent: str, subagent: str) -> None:
        await self._transport.request("DELETE", f"/api/v1/agent/{agent}/subagents/{subagent}")

    async def list_tools(self, agent: str, subagent: str) -> list[Tool]:
        data = await self._transport.get_json(f"/api/v1/agent/{agent}/subagents/{subagent}/tools")
        return [Tool.model_validate(item) for item in data]

    async def assign_tool(self, agent: str, subagent: str, *, tool: str) -> dict[str, Any]:
        return await self._transport.post_json(
            f"/api/v1/agent/{agent}/subagents/{subagent}/tools",
            json_body={"tool_name": tool},
        )

    async def unassign_tool(self, agent: str, subagent: str, *, tool: str) -> None:
        await self._transport.request(
            "DELETE",
            f"/api/v1/agent/{agent}/subagents/{subagent}/tools/{tool}",
        )


class AsyncAgentPromptsResource(AsyncResource):
    """`client.agents.prompts.*` — prompt blocks and saved configurations."""

    async def list_blocks(self, agent: str) -> dict[str, Any]:
        return await self._transport.get_json(f"/api/v1/agent/{agent}/prompts/blocks")

    async def get_block(self, agent: str, block_id: str) -> dict[str, Any]:
        return await self._transport.get_json(f"/api/v1/agent/{agent}/prompts/blocks/{block_id}")

    async def get_config(self, agent: str) -> dict[str, Any]:
        return await self._transport.get_json(f"/api/v1/agent/{agent}/prompts/config")

    async def save(self, agent: str, *, configuration: dict[str, Any]) -> dict[str, Any]:
        return await self._transport.post_json(
            f"/api/v1/agent/{agent}/prompts/config",
            json_body=configuration,
        )

    async def reset(self, agent: str) -> dict[str, Any]:
        return await self._transport.delete_json(f"/api/v1/agent/{agent}/prompts/config")

    async def preview(self, agent: str, *, configuration: dict[str, Any]) -> dict[str, Any]:
        return await self._transport.post_json(
            f"/api/v1/agent/{agent}/prompts/preview",
            json_body=configuration,
        )

    async def full_preview(self, agent: str, *, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._transport.post_json(
            f"/api/v1/agent/{agent}/prompts/full-preview",
            json_body=payload,
        )

    async def validate(self, agent: str, *, configuration: dict[str, Any]) -> dict[str, Any]:
        return await self._transport.post_json(
            f"/api/v1/agent/{agent}/prompts/validate",
            json_body=configuration,
        )

    async def analyze(self, agent: str, *, configuration: dict[str, Any]) -> dict[str, Any]:
        return await self._transport.post_json(
            f"/api/v1/agent/{agent}/prompts/analyze",
            json_body=configuration,
        )


class AsyncAgentKnowledgeBasesResource(AsyncResource):
    """`client.agents.knowledge_bases.*` — KBs scoped to a specific agent."""

    async def list(self, agent: str) -> list[KnowledgeBase]:
        data = await self._transport.get_json(f"/api/v1/agent/{agent}/kb")
        return [KnowledgeBase.model_validate(item) for item in data["knowledge_bases"]]

    async def search(
        self,
        agent: str,
        kb: str,
        *,
        query: str,
        limit: int = 10,
        threshold: float = 0.3,
        **extra: Any,
    ) -> list[KBChunk]:
        payload: dict[str, Any] = {"query": query, "limit": limit, "threshold": threshold}
        payload.update(extra)
        data = await self._transport.post_json(
            f"/api/v1/agent/{agent}/kb/{kb}/search",
            json_body=payload,
        )
        return [KBChunk.model_validate(item) for item in data["documents"]]


class AsyncAgentsResource(AsyncResource):
    """`client.agents.*` — agent CRUD and execution.

    Every method that takes an `agent` argument expects the agent's UUID, which
    matches the server contract at `/api/v1/agent/{agent_id}/...`. Resolve a
    name to an id once with `client.agents.list()` and reuse the id for
    subsequent calls.
    """

    def __init__(self, transport: Any, *, client: AsyncAgentFlow) -> None:
        super().__init__(transport)
        self._client = client
        self.tools = AsyncAgentToolsResource(transport)
        self.subagents = AsyncAgentSubagentsResource(transport)
        self.prompts = AsyncAgentPromptsResource(transport)
        self.knowledge_bases = AsyncAgentKnowledgeBasesResource(transport)

    async def list(self) -> list[Agent]:
        data = await self._transport.get_json("/api/v1/agent/")
        return [Agent.model_validate(item) for item in data]

    async def retrieve(self, agent: str) -> Agent:
        data = await self._transport.get_json(f"/api/v1/agent/{agent}")
        return Agent.model_validate(data)

    async def update(
        self,
        agent: str,
        **fields: Any,
    ) -> Agent:
        """Patch agent config and re-fetch the canonical `Agent`.

        The server's PATCH `/config` endpoint returns config-only data (no `id`);
        we re-fetch via `retrieve` so callers always get a consistent `Agent`.
        """
        if not fields:
            raise ValueError("No fields supplied to update")
        await self._transport.patch_json(f"/api/v1/agent/{agent}/config", json_body=fields)
        return await self.retrieve(agent)

    async def replace(self, agent: str, *, configuration: dict[str, Any]) -> Agent:
        """Replace agent config and re-fetch the canonical `Agent`."""
        await self._transport.put_json(f"/api/v1/agent/{agent}/config", json_body=configuration)
        return await self.retrieve(agent)

    async def delete(self, agent: str) -> None:
        await self._transport.request("DELETE", f"/api/v1/agent/{agent}")

    async def get_config(self, agent: str) -> dict[str, Any]:
        return await self._transport.get_json(f"/api/v1/agent/{agent}/config")

    async def run(
        self,
        *,
        agent: str,
        message: str,
        conversation_id: str | None = None,
        options: RunOptions | None = None,
    ) -> RunResult:
        """Single-turn agent run; returns a typed `RunResult`.

        Sugar for `client.conversations.create(agent=agent).send(message, options=options)`.
        For multi-turn use `conversations.create(...)` directly; for streaming
        use `conv.stream(...)`.
        """
        conv = await self._client.conversations.create(agent=agent, conversation_id=conversation_id)
        return await conv.send(message, options=options)

    async def stream(
        self,
        *,
        agent: str,
        message: str,
        conversation_id: str | None = None,
        options: RunOptions | None = None,
    ) -> AsyncIterator[Event]:
        """Stream typed events for a single-turn agent run."""
        conv = await self._client.conversations.create(agent=agent, conversation_id=conversation_id)
        async for event in conv.stream(message, options=options):
            yield event


__all__ = [
    "AsyncAgentsResource",
    "AsyncAgentToolsResource",
    "AsyncAgentSubagentsResource",
    "AsyncAgentPromptsResource",
    "AsyncAgentKnowledgeBasesResource",
]
