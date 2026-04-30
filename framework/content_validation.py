"""
Startup validation for registered content.

Walks every prompt block's ``agents=`` list and verifies each name matches a
registered agent implementation. Unknown names produce WARN logs with a
suggestion when a close match exists.

Skill + artifact assignments are FK-enforced at insert time (junction tables
reference ``agents.agent_id``), so they don't need this kind of validation.

Also emits the single startup summary log line::

    [startup] Content discovered — prompts: 21 (14 static, 7 dynamic),
              artifacts: 11, skills: 8. Validation: OK.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import difflib

from framework.agents.agent_factory import AgentFactory
from framework.artifacts.defaults import load_artifact_defaults
from framework.knowledge.kb_templates import load_kb_templates
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import prompt_block_registry
from framework.skills.defaults import load_skill_defaults

logger = get_logger()


@dataclass(slots=True)
class ContentCounts:
    prompt_blocks_static: int = 0
    prompt_blocks_dynamic: int = 0
    artifacts: int = 0
    skills: int = 0
    knowledge_base_templates: int = 0
    validation_warnings: list[str] = field(default_factory=list)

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


def _validate_targeting(counts: ContentCounts) -> None:
    """WARN on prompt-block / default-skill / default-artifact references to
    unknown agent names. Junction-table assignments are FK-enforced separately."""
    known = _known_agent_names()
    if not known:
        return

    for reg in prompt_block_registry.get_all_blocks():
        for name in reg.agents:
            if name not in known:
                msg = f"prompt block {reg.name!r} targets unknown agent {name!r}{_suggest(name, known)}"
                counts.validation_warnings.append(msg)
                logger.warning(f"[validation] {msg}")

    for default in load_artifact_defaults():
        for name in default.default_agents:
            if name not in known:
                msg = f"artifact default {default.name!r} targets unknown agent {name!r}{_suggest(name, known)}"
                counts.validation_warnings.append(msg)
                logger.warning(f"[validation] {msg}")

    for default in load_skill_defaults():
        for name in default.default_agents:
            if name not in known:
                msg = f"skill default {default.name!r} targets unknown agent {name!r}{_suggest(name, known)}"
                counts.validation_warnings.append(msg)
                logger.warning(f"[validation] {msg}")

    for template in load_kb_templates():
        for name in template.agents:
            if name not in known:
                msg = f"KB template {template.key!r} targets unknown agent {name!r}{_suggest(name, known)}"
                counts.validation_warnings.append(msg)
                logger.warning(f"[validation] {msg}")


def validate_and_summarize(*, strict: bool = False) -> ContentCounts:
    counts = ContentCounts()
    counts.prompt_blocks_static, counts.prompt_blocks_dynamic = _count_prompt_blocks()
    counts.artifacts = len(load_artifact_defaults())
    counts.skills = len(load_skill_defaults())
    counts.knowledge_base_templates = len(load_kb_templates())

    _validate_targeting(counts)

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
