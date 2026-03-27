"""
Context Engine — @context_block decorator and registry.

Mirrors the @tool pattern: decorated async functions are auto-discovered at
startup and registered with the global context block registry. Each block
declares which agent(s) it belongs to via the ``agent`` parameter.

At request time, ``build_blocks`` runs builders in parallel and returns a
``dict[str, str]`` of name -> rendered content, ready for injection into
runtime_prompt_blocks.

Caching is per-conversation: the caller (PromptMixin) builds blocks once on
the first turn and reuses the snapshot for the rest of the conversation.

Usage:
    from framework.context.engine import context_block

    @context_block(agent="MainAgent", name="crm_context")
    async def build_crm_context_block() -> str:
        ...
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

BlockBuilder = Callable[[], Coroutine[Any, Any, str | None]]


@dataclass(slots=True)
class ContextBlockRegistration:
    name: str
    builder: BlockBuilder
    agents: list[str]


class ContextBlockRegistry:
    """Global registry for context blocks, populated by @context_block decorators."""

    def __init__(self) -> None:
        self._blocks: dict[str, ContextBlockRegistration] = {}

    def register(self, registration: ContextBlockRegistration) -> None:
        if registration.name in self._blocks:
            logger.debug("Replacing context block '%s'", registration.name)
        self._blocks[registration.name] = registration
        logger.debug(
            "Registered context block '%s' for agents: %s",
            registration.name,
            registration.agents or "all",
        )

    def get_blocks_for_agent(self, agent_name: str) -> list[ContextBlockRegistration]:
        return [
            reg
            for reg in self._blocks.values()
            if not reg.agents or agent_name in reg.agents
        ]

    def get_all_blocks(self) -> list[ContextBlockRegistration]:
        return list(self._blocks.values())

    async def build_blocks(
        self,
        agent_name: str,
        *,
        names: list[str] | None = None,
    ) -> dict[str, str]:
        """Build context blocks for an agent, running builders in parallel.

        Args:
            agent_name: Active agent name (filters blocks by agent assignment).
            names: If provided, only build blocks with these names.

        Returns:
            dict mapping block name to rendered content string.
        """
        candidates = self.get_blocks_for_agent(agent_name)
        if names:
            name_set = set(names)
            candidates = [c for c in candidates if c.name in name_set]

        if not candidates:
            return {}

        built = await asyncio.gather(
            *(self._run_builder(reg) for reg in candidates),
            return_exceptions=True,
        )

        results: dict[str, str] = {}
        for reg, result in zip(candidates, built):
            if isinstance(result, Exception):
                logger.warning("Context block '%s' failed: %s", reg.name, result)
                continue
            if isinstance(result, str) and result.strip():
                results[reg.name] = result.strip()

        return results

    @staticmethod
    async def _run_builder(reg: ContextBlockRegistration) -> str | None:
        return await reg.builder()


global_context_registry = ContextBlockRegistry()


def context_block(
    agent: str | list[str],
    name: str,
) -> Callable[[BlockBuilder], BlockBuilder]:
    """Decorator to register an async function as a context block.

    Mirrors ``@tool(agent=..., name=...)`` — the decorated function is
    auto-registered with the global context block registry at import time.

    Args:
        agent: Agent name(s) this block is assigned to.
        name: Unique block name (used as key in runtime_prompt_blocks).
    """
    if isinstance(agent, str):
        agents = [agent.strip()] if agent.strip() else []
    elif isinstance(agent, list):
        agents = [a.strip() for a in agent if isinstance(a, str) and a.strip()]
    else:
        raise TypeError(f"agent must be str | list[str], got {type(agent)}")

    def decorator(fn: BlockBuilder) -> BlockBuilder:
        registration = ContextBlockRegistration(
            name=name,
            builder=fn,
            agents=agents,
        )
        global_context_registry.register(registration)
        return fn

    return decorator
