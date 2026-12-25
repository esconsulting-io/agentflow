"""Content-free warnings for authors reviewing instructions before publishing a skill."""

from collections.abc import Iterable
import re
from typing import Literal

from agentflow_core.security.redaction import SENSITIVE_VALUE_PATTERNS

SkillReviewFlag = Literal["external_url", "credential", "hidden_unicode", "instruction_override", "side_effect_tool"]

# Flag invisible direction/format controls, while leaving ordinary Unicode scripts and emoji intact.
_CHECKS: dict[SkillReviewFlag, tuple[re.Pattern[str], ...]] = {
    "external_url": (re.compile(r"https?://", re.I),),
    "credential": SENSITIVE_VALUE_PATTERNS,
    "hidden_unicode": (re.compile("[\u200b\u202a-\u202e\u2066-\u2069\ufeff]"),),
    "instruction_override": (
        re.compile(r"\b(?:ignore|override) (?:all )?(?:previous|prior|system) instructions\b", re.I),
    ),
    "side_effect_tool": (
        re.compile(r"\b(?:call|invoke|use|run)\s+`?(?:send|delete|publish|transfer|upload)_[a-z][a-z0-9_]*\b", re.I),
    ),
}


def skill_review_flags(texts: Iterable[str]) -> list[SkillReviewFlag]:
    """Return each matching category once. Audit records and previews never echo matched text."""
    found: set[SkillReviewFlag] = set()
    for text in texts:
        for flag, patterns in _CHECKS.items():
            if flag not in found and any(pattern.search(text) for pattern in patterns):
                found.add(flag)
    return sorted(found)
