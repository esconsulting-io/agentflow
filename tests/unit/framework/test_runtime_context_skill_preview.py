"""RuntimeContext refuses a skill preview, which runs through its evaluation's proposed setup."""

import pytest

from agentflow_core.execution.runtime_context import RuntimeContext


def test_untrusted_skill_preview_is_rejected() -> None:
    with pytest.raises(ValueError, match="evaluation's proposed setup"):
        RuntimeContext(memory_enabled=True, skill_preview={"draft_id": "untrusted"})  # type: ignore[arg-type]


def test_absent_skill_preview_is_accepted() -> None:
    assert RuntimeContext(memory_enabled=True).skill_preview is None
