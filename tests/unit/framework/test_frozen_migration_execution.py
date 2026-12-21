"""A historical execution replacement may run only with its reviewed source and dependency bytes."""

from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.runtime.migration import RevisionStep
from alembic.script import ScriptDirectory
import pytest

from agentflow_core._migration_imports import migration_imports
from agentflow_core.migrations import reconciled_history


@pytest.mark.parametrize(
    "revision_id",
    [
        "0131_prompt_builder_authoring",
        "0366_kb_fixed_vector_fields",
        "0367_kb_exact_settings",
        "0231_legacy_attempt_cutoff",
        "0388_retire_bedrock_claude_eol_models",
    ],
)
@pytest.mark.parametrize("changed", ["historical_source", "frozen_dependency"])
@migration_imports()
def test_frozen_migration_planner_rejects_unreviewed_execution_bytes(monkeypatch, changed, revision_id):
    script = ScriptDirectory.from_config(Config(str(Path(__file__).resolve().parents[3] / "alembic.ini")))
    revision = script.get_revision(revision_id)
    step = RevisionStep(script.revision_map, revision, is_upgrade=True)
    if changed == "historical_source":
        monkeypatch.setitem(reconciled_history._MANIFEST["sha256"], revision_id, "0" * 64)
        message = "differs from its frozen reconciliation input"
    else:
        if revision_id in reconciled_history._MANIFEST["execution_dependencies"]:
            hashes = reconciled_history._MANIFEST["execution_dependencies"][revision_id]
            dependency = next(iter(hashes))
            message = "Historical migration execution dependency changed"
        else:
            hashes = reconciled_history._MANIFEST["frozen_executions"][revision_id]["files"]
            dependency = (
                "prompt_template_contract_v1.py" if revision_id.startswith("0131") else "frozen_kb_fingerprint_v1.py"
            )
            message = "Frozen migration execution dependency changed"
        monkeypatch.setitem(hashes, dependency, "0" * 64)
    context = MigrationContext.configure(dialect_name="postgresql", opts={"script": script})
    with pytest.raises(RuntimeError, match=message):
        # No earlier autocommit operation may be yielded before a later dependency is checked.
        next(
            reconciled_history.reconciled_steps(lambda _heads, _context: [object(), step])(
                (revision.down_revision,), context
            )
        )
