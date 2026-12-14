"""Public agent classes. Lightweight domain imports do not initialize the execution runtime."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from framework.agents.agent import Agent
    from framework.agents.sub_agent import SubAgent

__all__ = ["Agent", "SubAgent"]


def __getattr__(name: str):
    if name == "Agent":
        from framework.agents.agent import (  # noqa: PLC0415  # LAYER-1: lightweight agent package exports avoid loading the execution runtime
            Agent,
        )

        return Agent
    if name == "SubAgent":
        from framework.agents.sub_agent import (  # noqa: PLC0415  # LAYER-1: lightweight agent package exports avoid loading the execution runtime
            SubAgent,
        )

        return SubAgent
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
