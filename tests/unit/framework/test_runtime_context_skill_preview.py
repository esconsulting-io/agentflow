"""RuntimeContext accepts only a trusted SkillPreviewDefinition as its skill preview."""

import pytest

from framework.execution.runtime_context import RuntimeContext


def test_untrusted_skill_preview_is_rejected() -> None:
    with pytest.raises(ValueError, match="Skill preview requires a trusted accepted definition"):
        RuntimeContext(memory_enabled=True, skill_preview={"draft_id": "untrusted"})  # type: ignore[arg-type]


def test_absent_skill_preview_is_accepted() -> None:
    assert RuntimeContext(memory_enabled=True).skill_preview is None
