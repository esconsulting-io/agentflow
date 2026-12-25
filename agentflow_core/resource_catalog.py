"""The resources bound to an execution after applying assignments and policy."""

from dataclasses import dataclass

from agentflow_core.artifacts.catalog import Artifact
from agentflow_core.skills.skill import Skill


@dataclass(frozen=True)
class RuntimeResourceCatalog:
    skills: list[Skill]
    artifacts: list[Artifact]
    tool_names: frozenset[str] = frozenset()
    unavailable_tool_names: frozenset[str] = frozenset()
