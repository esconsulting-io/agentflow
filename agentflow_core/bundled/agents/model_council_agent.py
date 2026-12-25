"""Public import facade for the selectable first-party Model Council agent."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow_core.first_party.model_council.agent import COUNCIL_ROLE, MODEL_COUNCIL_AGENT_NAME, ModelCouncilAgent

__all__ = ["COUNCIL_ROLE", "MODEL_COUNCIL_AGENT_NAME", "ModelCouncilAgent"]


def __getattr__(name: str):
    if name in __all__:
        from agentflow_core.first_party.model_council import (  # noqa: PLC0415  # LAYER-1[public-export]: package discovery must not activate an unselected Model Council agent
            agent,
        )

        return getattr(agent, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
