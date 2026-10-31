"""Project batched resource associations through the existing agent policy."""

from collections.abc import Mapping, Sequence
from typing import Any


def visible_agent_associations(associations: Mapping[str, Sequence[str]], *, principal: Any) -> dict[str, list[str]]:
    # Keep service-first imports independent of agent/runtime initialization.
    from framework.agents.access import agent_is_accessible

    names = {name for assigned in associations.values() for name in assigned}
    visible = {name for name in names if agent_is_accessible(name, principal)}
    return {
        resource_id: [name for name in assigned if name in visible] for resource_id, assigned in associations.items()
    }
