"""Public agent classes. Lightweight domain imports do not initialize the execution runtime."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow_core.agents.agent import Agent
    from agentflow_core.agents.sub_agent import SubAgent

__all__ = ["Agent", "SubAgent"]


def __getattr__(name: str):
    if name == "Agent":
        from agentflow_core.agents.agent import (  # noqa: PLC0415  # LAYER-1[public-export]: reading agent types must not initialize the execution runtime
            Agent,
        )

        return Agent
    if name == "SubAgent":
        from agentflow_core.agents.sub_agent import (  # noqa: PLC0415  # LAYER-1[public-export]: reading agent types must not initialize the execution runtime
            SubAgent,
        )

        return SubAgent
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
