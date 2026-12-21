"""Unsafe downgrades across the reconciled history fail before a caller can execute any autocommit step."""

from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
import pytest

from agentflow_core._migration_imports import migration_imports
from agentflow_core.migrations.reconciled_history import reconciled_steps


@pytest.mark.parametrize("target", ["base", "0384_drop_retired_tool_skill_requirements"])
@migration_imports()
def test_shared_downgrade_is_preflighted_before_any_step(target: str) -> None:
    root = Path(__file__).resolve().parents[3]
    script = ScriptDirectory.from_config(Config(str(root / "alembic.ini")))
    context = MigrationContext.configure(dialect_name="postgresql", opts={"script": script})
    steps = reconciled_steps(lambda heads, _: script._downgrade_revs(target, heads))(
        ("0385_agent_message_shared",), context
    )

    if target == "base":
        # Even the initial no-op merge must not be yielded: the later index step commits independently.
        with pytest.raises(RuntimeError, match="A shared alpha cannot be downgraded into divergent histories"):
            next(steps)
    else:
        assert [step.revision.revision for step in steps] == ["0385_agent_message_shared"]
