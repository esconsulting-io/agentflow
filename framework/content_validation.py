"""
Startup validation for registered content.

Walks every prompt block, skill, artifact, and KB-template ``agents=`` list
and verifies each name matches a registered agent implementation. Unknown
names produce WARN logs with a suggestion when a close match exists.

Also emits the single startup summary log line::

    [startup] Content discovered — prompts: 21 (14 static, 7 dynamic),
              artifacts: 11, skills: 8. Validation: OK.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import difflib

from framework.agents.agent_factory import AgentFactory
from framework.artifacts.defaults import ArtifactDefault, load_artifact_defaults
from framework.knowledge.kb_templates import KnowledgeBaseTemplate, load_kb_templates
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import prompt_block_registry
from framework.skills.defaults import SkillDefault, load_skill_defaults

logger = get_logger()


@dataclass(frozen=True, slots=True)
class ContentCounts:
    prompt_blocks_static: int
    prompt_blocks_dynamic: int
    artifacts: int
    skills: int
    knowledge_base_templates: int
    validation_warnings: tuple[str, ...]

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


def _known_agent_names() -> set[str]:
    return set(AgentFactory.list_implementations())


def _suggest(unknown: str, known: set[str]) -> str:
    candidates = difflib.get_close_matches(unknown, known, n=1, cutoff=0.6)
    return f" (did you mean {candidates[0]!r}?)" if candidates else ""


def _validate_targeting(
    *,
    artifact_defaults: Sequence[ArtifactDefault],
    skill_defaults: Sequence[SkillDefault],
    kb_templates: Sequence[KnowledgeBaseTemplate],
) -> list[str]:
    """Return a WARN for each prompt-block / default-skill / default-artifact / KB-template
    reference to an unknown agent name. Junction-table assignments are FK-enforced separately."""
    known = _known_agent_names()
    if not known:
        return []

    targets: list[tuple[str, str, Sequence[str]]] = [
        *(("prompt block", reg.name, reg.agents) for reg in prompt_block_registry.get_all_blocks()),
        *(("artifact default", default.name, default.default_agents) for default in artifact_defaults),
        *(("skill default", default.name, default.default_agents) for default in skill_defaults),
        *(("KB template", template.key, template.agents) for template in kb_templates),
    ]
    warnings: list[str] = []
    for label, owner, agents in targets:
        for name in agents:
            if name not in known:
                message = f"{label} {owner!r} targets unknown agent {name!r}{_suggest(name, known)}"
                logger.warning(f"[validation] {message}")
                warnings.append(message)
    return warnings


def validate_and_summarize(*, strict: bool = False) -> ContentCounts:
    """Count discovered content, warn on unknown agent targets, and log the startup summary.

    KB-template discovery honors ``strict``; artifact discovery follows
    ``AGENTFLOW_STRICT_DISCOVERY``; skill discovery always raises on an invalid
    skill. In strict mode
    any targeting warning raises ``ValueError`` after the summary is logged.
    """
    prompt_blocks_static, prompt_blocks_dynamic = _count_prompt_blocks()
    artifact_defaults = load_artifact_defaults()
    skill_defaults = load_skill_defaults()
    kb_templates = load_kb_templates(strict=strict)
    counts = ContentCounts(
        prompt_blocks_static=prompt_blocks_static,
        prompt_blocks_dynamic=prompt_blocks_dynamic,
        artifacts=len(artifact_defaults),
        skills=len(skill_defaults),
        knowledge_base_templates=len(kb_templates),
        validation_warnings=tuple(
            _validate_targeting(
                artifact_defaults=artifact_defaults,
                skill_defaults=skill_defaults,
                kb_templates=kb_templates,
            )
        ),
    )

    validation = "OK" if not counts.validation_warnings else f"{len(counts.validation_warnings)} WARN"
    logger.info(
        f"[startup] Content discovered — prompts: {counts.prompt_blocks_total} "
        f"({counts.prompt_blocks_static} static, {counts.prompt_blocks_dynamic} dynamic), "
        f"artifacts: {counts.artifacts}, skills: {counts.skills}, "
        f"KB templates: {counts.knowledge_base_templates}. Validation: {validation}."
    )
    if strict and counts.validation_warnings:
        raise ValueError("Content validation failed: " + "; ".join(counts.validation_warnings))
    return counts


__all__ = ["ContentCounts", "validate_and_summarize"]
