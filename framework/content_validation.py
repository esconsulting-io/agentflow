"""
Startup validation for registered content.

After prompt blocks, artifacts, and skills finish discovery, walk every
``agent=[...]`` / ``agents:`` targeting field and verify each name matches
a registered agent implementation. Unknown names produce WARN logs with a
suggestion when a close match exists — catching typos at startup rather
than silently at render time.

Also emits the single structured summary log line used by dev + ops to
eyeball a healthy startup at a glance::

    [startup] Content discovered — prompts: 21 (14 static, 7 dynamic),
              artifacts: 11, skills: 8. Validation: OK.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import difflib

from framework.agents.agent_factory import AgentFactory
from framework.artifacts.artifact import ARTIFACTS
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import global_prompt_block_registry
from framework.skills import global_skill_registry

logger = get_logger()


@dataclass(slots=True)
class ContentCounts:
    prompt_blocks_static: int = 0
    prompt_blocks_dynamic: int = 0
    artifacts: int = 0
    skills: int = 0
    validation_warnings: list[str] = field(default_factory=list)

    @property
    def prompt_blocks_total(self) -> int:
        return self.prompt_blocks_static + self.prompt_blocks_dynamic


def _count_prompt_blocks() -> tuple[int, int]:
    """Return (static, dynamic) block counts from the prompt registry."""
    static = 0
    dynamic = 0
    for reg in global_prompt_block_registry.get_all_blocks():
        if reg.content is not None:
            static += 1
        elif reg.builder is not None:
            dynamic += 1
        # Sync-renderer-only blocks aren't counted in either bucket —
        # they're internal helpers, not content the SDK surfaces.
    return static, dynamic


def _known_agent_names() -> set[str]:
    """Names of every registered agent implementation."""
    return set(AgentFactory.list_implementations())


def _suggest(unknown: str, known: set[str]) -> str:
    """Return a ' (did you mean X?)' hint, or '' if no close match."""
    candidates = difflib.get_close_matches(unknown, known, n=1, cutoff=0.6)
    return f" (did you mean {candidates[0]!r}?)" if candidates else ""


def _validate_targeting(counts: ContentCounts) -> None:
    """WARN on every agent-name reference that doesn't match a registered agent."""
    known = _known_agent_names()
    if not known:
        # Happens in test contexts that don't register agents — skip silently.
        return

    # Prompt blocks
    for reg in global_prompt_block_registry.get_all_blocks():
        for name in reg.agents:
            if name not in known:
                msg = f"prompt block {reg.name!r} targets unknown agent {name!r}{_suggest(name, known)}"
                counts.validation_warnings.append(msg)
                logger.warning(f"[validation] {msg}")

    # Artifacts
    for spec in ARTIFACTS.values():
        for name in spec.agents:
            if name not in known:
                msg = f"artifact {spec.type_name!r} targets unknown agent {name!r}{_suggest(name, known)}"
                counts.validation_warnings.append(msg)
                logger.warning(f"[validation] {msg}")

    # Skills
    for skill in global_skill_registry.get_catalog():
        for name in skill.agents:
            if name not in known:
                msg = f"skill {skill.name!r} targets unknown agent {name!r}{_suggest(name, known)}"
                counts.validation_warnings.append(msg)
                logger.warning(f"[validation] {msg}")


def validate_and_summarize() -> ContentCounts:
    """Run targeting validation and emit the startup summary log line."""
    counts = ContentCounts()
    counts.prompt_blocks_static, counts.prompt_blocks_dynamic = _count_prompt_blocks()
    counts.artifacts = len(ARTIFACTS)
    counts.skills = len(global_skill_registry.get_catalog())

    _validate_targeting(counts)

    validation = "OK" if not counts.validation_warnings else f"{len(counts.validation_warnings)} WARN"
    logger.info(
        f"[startup] Content discovered — prompts: {counts.prompt_blocks_total} "
        f"({counts.prompt_blocks_static} static, {counts.prompt_blocks_dynamic} dynamic), "
        f"artifacts: {counts.artifacts}, skills: {counts.skills}. Validation: {validation}."
    )
    return counts


__all__ = ["ContentCounts", "validate_and_summarize"]
