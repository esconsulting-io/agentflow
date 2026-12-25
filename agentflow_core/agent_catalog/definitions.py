"""Access to code-owned agent metadata without loading the execution runtime."""

from collections.abc import Mapping
from typing import Protocol

from agentflow_core.models.agent_models import AgentAccess
from agentflow_core.utils.startup_slot import StartupSlot


class AgentDefinitions(Protocol):
    def ensure_implementations_registered(self) -> None: ...
    def is_registered(self, agent_name: str) -> bool: ...
    def list_implementations(self) -> Mapping[str, type[object]]: ...
    def agent_access(self, agent_name: str) -> AgentAccess: ...


agent_definitions: StartupSlot[AgentDefinitions] = StartupSlot(
    missing="Agent definitions are unavailable. Initialize the agent factory before reading code-owned agent metadata."
)
