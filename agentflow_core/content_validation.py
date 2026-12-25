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
import difflib

from agentflow_core.artifacts.defaults import load_artifact_defaults
from agentflow_core.knowledge.kb_templates import load_kb_templates
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.skills.defaults import load_skill_defaults

logger = get_logger()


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


def log_content_summary() -> None:
    """Count discovered content and log the startup summary."""
    block_types = [reg.block_type for reg in prompt_block_registry.get_all_blocks()]
    static_blocks = block_types.count("static")
    dynamic_blocks = block_types.count("dynamic")
    logger.info(
        f"[startup] Content discovered — prompts: {len(block_types)} "
        f"({static_blocks} static, {dynamic_blocks} dynamic), "
        f"artifacts: {len(load_artifact_defaults())}, skills: {len(load_skill_defaults())}, "
        f"KB templates: {len(load_kb_templates())}."
    )


__all__ = ["log_content_summary", "validate_content_targeting"]
