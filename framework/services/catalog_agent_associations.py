"""Project batched resource associations through the existing agent policy."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from framework.identity.principal import AuthenticatedPrincipal


@dataclass(frozen=True, slots=True)
class AgentRef:
    """An active agent bound to a catalog resource."""

    id: str
    name: str


_Assigned = TypeVar("_Assigned", str, AgentRef)


def visible_agent_associations(
    associations: Mapping[str, Sequence[_Assigned]], *, principal: AuthenticatedPrincipal | None
) -> dict[str, list[_Assigned]]:
    """Drop the agents ``principal`` may not see from each resource's agent names or refs."""
    # Keep service-first imports independent of agent/runtime initialization.
    from framework.agents.access import agent_is_accessible  # noqa: PLC0415  # LAYER-1: import cycle with agents.access

    def name_of(agent: _Assigned) -> str:
        return agent if isinstance(agent, str) else agent.name

    names = {name_of(agent) for assigned in associations.values() for agent in assigned}
    visible = {name for name in names if agent_is_accessible(name, principal)}
    return {
        resource_id: [agent for agent in assigned if name_of(agent) in visible]
        for resource_id, assigned in associations.items()
    }
