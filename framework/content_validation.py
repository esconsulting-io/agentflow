"""
Validation and startup summary for registered content.

``validate_content_targeting`` walks every prompt block, skill, artifact, and
KB-template ``agents=`` list and raises when a name is not a registered agent
implementation, suggesting a close match when one exists.

``log_content_summary`` emits the single startup summary log line::

    [startup] Content discovered — prompts: 21 (14 static, 7 dynamic),
              artifacts: 11, skills: 8, KB templates: 2.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
import difflib

from framework.artifacts.defaults import load_artifact_defaults
from framework.knowledge.kb_templates import load_kb_templates
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import prompt_block_registry
from framework.skills.defaults import load_skill_defaults

logger = get_logger()


@dataclass(frozen=True, slots=True)
class ContentCounts:
    prompt_blocks_static: int
    prompt_blocks_dynamic: int
    artifacts: int
    skills: int
    knowledge_base_templates: int

    @property
    def prompt_blocks_total(self) -> int:
        return self.prompt_blocks_static + self.prompt_blocks_dynamic


def _count_prompt_blocks() -> tuple[int, int]:
    static = 0
    dynamic = 0
    for reg in prompt_block_registry.get_all_blocks():
        if reg.content is not None:
            static += 1
        elif reg.builder is not None:
            dynamic += 1
    return static, dynamic


def _suggest(unknown: str, known: Collection[str]) -> str:
    candidates = difflib.get_close_matches(unknown, known, n=1, cutoff=0.6)
    return f" (did you mean {candidates[0]!r}?)" if candidates else ""


def validate_content_targeting(registered_agent_names: Collection[str]) -> None:
    """Raise when a prompt block, default skill, default artifact or KB template targets an unknown agent.

    Junction-table assignments are FK-enforced separately.
    """
    targets = [
        *(("prompt block", reg.name, reg.agents) for reg in prompt_block_registry.get_all_blocks()),
        *(("artifact default", default.name, default.default_agents) for default in load_artifact_defaults()),
        *(("skill default", default.name, default.default_agents) for default in load_skill_defaults()),
        *(("KB template", template.key, template.agents) for template in load_kb_templates()),
    ]
    unknown = [
        f"{label} {owner!r} targets unknown agent {name!r}{_suggest(name, registered_agent_names)}"
        for label, owner, agents in targets
        for name in agents
        if name not in registered_agent_names
    ]
    if unknown:
        raise ValueError("Content validation failed: " + "; ".join(unknown))


def log_content_summary() -> ContentCounts:
    """Count discovered content and log the startup summary."""
    prompt_blocks_static, prompt_blocks_dynamic = _count_prompt_blocks()
    counts = ContentCounts(
        prompt_blocks_static=prompt_blocks_static,
        prompt_blocks_dynamic=prompt_blocks_dynamic,
        artifacts=len(load_artifact_defaults()),
        skills=len(load_skill_defaults()),
        knowledge_base_templates=len(load_kb_templates()),
    )
    logger.info(
        f"[startup] Content discovered — prompts: {counts.prompt_blocks_total} "
        f"({counts.prompt_blocks_static} static, {counts.prompt_blocks_dynamic} dynamic), "
        f"artifacts: {counts.artifacts}, skills: {counts.skills}, "
        f"KB templates: {counts.knowledge_base_templates}."
    )
    return counts


__all__ = ["ContentCounts", "log_content_summary", "validate_content_targeting"]
