"""MIG-2 to MIG-5 (rules/mig_migration_lint.py): the whole-tree naming rule, the watermark, waivers, the real tree.

The per-file rules (MIG-3, MIG-4, MIG-5) are also exercised by their fixtures under rules/fixtures/mig_lint_*.
"""

from __future__ import annotations

from pathlib import Path
import textwrap

import pytest

from agentflow_core.migrations.irreversible import IrreversibleMigration
from agentflow_core.migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently
from rules import mig_migration_lint as mig
from rules.engine import core
from rules.engine.repo import Repo

_GOOD = '''
"""Add widget flags."""

from alembic import op
import sqlalchemy as sa

from migrations import online_index_v1
from agentflow_core.migrations.irreversible import IrreversibleMigration

revision = "0454_widget_flags"
down_revision = "0453_resource_author"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table("widgets", sa.Column("id", sa.Integer, primary_key=True))
    op.create_index("ix_widgets_id", "widgets", ["id"])
    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")
    online_index_v1.create_index_concurrently(
        "ix_conversations_flag", "CREATE INDEX CONCURRENTLY ix_conversations_flag ON conversations (id)"
    )


def downgrade() -> None:
    raise IrreversibleMigration("widgets may hold user data")
'''

RULES = {rule.id: rule for rule in mig.RULES}


def _tree(tmp_path: Path, revisions: dict[str, str]) -> Repo:
    versions = tmp_path / mig.VERSIONS
    versions.mkdir(parents=True)
    for name, body in revisions.items():
        (versions / name).write_text(textwrap.dedent(body), encoding="utf-8")
    return Repo(tmp_path)


def _findings(repo: Repo) -> list[tuple[str, int, str]]:
    found = core.collect(repo, list(RULES.values()))
    return sorted((finding.path, finding.line, finding.rule) for finding in found)


def _rules(tmp_path: Path, body: str, name: str = "0454_widget_flags.py") -> list[str]:
    return [rule for _, _, rule in _findings(_tree(tmp_path, {name: body}))]


def test_a_well_formed_revision_passes(tmp_path: Path) -> None:
    assert _rules(tmp_path, _GOOD) == []


@pytest.mark.parametrize(
    ("old", "new", "rule"),
    [
        ('revision = "0454_widget_flags"', 'revision = "0454_other"', "MIG-2/naming"),
        ('down_revision = "0453_resource_author"', 'down_revision = ("0453_a", "0453_b")', "MIG-2/naming"),
        ('    raise IrreversibleMigration("widgets may hold user data")', "    pass", "MIG-3/downgrade"),
        (
            '    raise IrreversibleMigration("widgets may hold user data")',
            '    raise NotImplementedError("Write the inverse")',
            "MIG-3/downgrade",
        ),
        (
            '    op.create_index("ix_widgets_id", "widgets", ["id"])',
            '    op.create_index("ix_conv", "conversations", ["id"])',
            "MIG-4/online-index",
        ),
        (
            '    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")',
            '    op.execute("CREATE INDEX ix_conv_raw ON conversations (id)")',
            "MIG-4/online-index",
        ),
        (
            '    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")',
            "    op.execute(\"SET LOCAL lock_timeout = '5s'\")",
            "MIG-4/timeout",
        ),
        (
            "from migrations import online_index_v1",
            "from migrations import online_index_v1\nfrom agentflow_core.database import models",
            "MIG-5/imports",
        ),
        (
            '    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")',
            "    op.execute(\"UPDATE conversation_parts SET status = 'done'\")",
            "MIG-5/hot-table",
        ),
    ],
)
def test_each_rule_reports_its_violation(tmp_path: Path, old: str, new: str, rule: str) -> None:
    assert old in _GOOD
    assert _rules(tmp_path, _GOOD.replace(old, new)) == [rule]


def test_function_local_imports_of_live_code_are_reported(tmp_path: Path) -> None:
    body = _GOOD.replace("def upgrade() -> None:\n", "def upgrade() -> None:\n    from config import settings\n")
    assert _rules(tmp_path, body) == ["MIG-5/imports"]


@pytest.mark.parametrize("table", mig.HOT_TABLES)
def test_every_hot_table_rejects_a_single_statement_rewrite(tmp_path: Path, table: str) -> None:
    body = _GOOD.replace(
        '    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")', f'    op.execute("UPDATE {table} SET x = 1")'
    )
    assert _rules(tmp_path, body) == ["MIG-5/hot-table"]


_BATCHED = (
    "    backfill_v1.run_batched(\n"
    '        "fill_kind",\n'
    '        "WITH batch AS (SELECT id FROM conversation_parts WHERE id > :after ORDER BY id LIMIT :batch_size) "\n'
    "        \"UPDATE conversation_parts p SET kind = 'message' FROM batch WHERE p.id = batch.id RETURNING p.id\",\n"
    '        start_after="",\n'
    "    )"
)


@pytest.mark.parametrize(
    ("extra", "expected"),
    [("", []), ('\n    op.execute("DELETE FROM conversation_parts WHERE kind IS NULL")', ["MIG-5/hot-table"])],
)
def test_backfill_v1_covers_only_the_statement_it_is_given(tmp_path: Path, extra: str, expected: list[str]) -> None:
    body = _GOOD.replace(
        "from migrations import online_index_v1", "from migrations import backfill_v1, online_index_v1"
    )
    body = body.replace('    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")', _BATCHED + extra)
    assert _rules(tmp_path, body) == expected


def test_hot_table_history_names_merged_revisions_that_still_rewrite_the_table() -> None:
    repo = Repo()
    for revision, table in mig.HOT_TABLE_HISTORY:
        tree = repo.source(f"{mig.VERSIONS}/{revision}.py").tree
        assert any(table in message for _, message in mig.hot_table(tree)), (revision, table)


def test_file_names_must_be_numbered_slugs(tmp_path: Path) -> None:
    body = _GOOD.replace('revision = "0454_widget_flags"', 'revision = "0454_Widget"')
    assert "MIG-2/naming" in _rules(tmp_path, body, name="0454_Widget.py")


def test_history_at_or_below_the_watermark_is_not_linted(tmp_path: Path) -> None:
    repo = _tree(
        tmp_path,
        {
            "0453_old.py": _GOOD.replace("    raise IrreversibleMigration", "    pass  #"),
            "0455_a.py": _GOOD.replace("0454_widget_flags", "0455_a"),
            "0455_b.py": _GOOD.replace("0454_widget_flags", "0455_b"),
        },
    )

    assert _findings(repo) == [("agentflow_core/migrations/versions/0455_b.py", 1, "MIG-2/naming")]


def test_a_waiver_must_name_a_declared_case(tmp_path: Path) -> None:
    statement = '    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")'
    write = '    op.execute("UPDATE kb_chunks SET x = 1 WHERE id = 1")'

    cased = f"{write}  # allow[MIG-5/hot-table:bounded-rows]: one seed row"
    assert _rules(tmp_path / "cased", _GOOD.replace(statement, cased)) == ["MIG-5/hot-table-allowed"]

    # The legacy pragma cannot name a case: on a blocking rule it is debt, and fails.
    legacy = f"{write}  # migration-lint: allow MIG-5/hot-table table is empty here"
    assert _rules(tmp_path / "legacy", _GOOD.replace(statement, legacy)) == ["MIG-5/hot-table"]


def _revision(revision: str, parent: str, imports: str = "") -> str:
    return f'''
"""Revision {revision}."""

from alembic import op
{imports}

revision = "{revision}"
down_revision = "{parent}"


def upgrade() -> None:
    op.execute("SELECT 1")


def downgrade() -> None:
    op.execute("SELECT 1")
'''


def _retired_helper_findings(tmp_path: Path, revisions: dict[str, str]) -> list[tuple[str, int, str]]:
    return [finding for finding in _findings(_tree(tmp_path, revisions)) if finding[2] == mig.RETIRED_HELPER]


def test_a_revision_after_the_cut_over_must_not_import_the_frozen_retirement_helper(tmp_path: Path) -> None:
    """Fails when a revision chained after 0480 can import the frozen ``model_retirement`` helper, which reads the
    ``llm_configurations.deleted_at`` column 0480 dropped, or when the message does not name its successor."""
    cut_over = "0480_drop_legacy_lifecycle_columns"
    repo = _tree(
        tmp_path,
        {
            "0479_before.py": _revision("0479_before", "0478_x", "from migrations import model_retirement"),
            f"{cut_over}.py": _revision(cut_over, "0479_before"),
            "0481_module.py": _revision("0481_module", cut_over, "from migrations import model_retirement"),
            "0482_name.py": _revision(
                "0482_name", "0481_module", "from migrations.model_retirement import retire_models"
            ),
            "0483_dotted.py": _revision(
                "0483_dotted", "0482_name", "import agentflow_core.migrations.model_retirement"
            ),
            "0484_successor.py": _revision(
                "0484_successor", "0483_dotted", "from migrations import model_retirement_v2"
            ),
        },
    )

    found = core.collect(repo, [RULES[mig.RETIRED_HELPER]])

    assert sorted((finding.path, finding.line) for finding in found) == [
        ("agentflow_core/migrations/versions/0481_module.py", 5),
        ("agentflow_core/migrations/versions/0482_name.py", 5),
        ("agentflow_core/migrations/versions/0483_dotted.py", 5),
    ]
    assert all("use agentflow_core.migrations.model_retirement_v2" in finding.message for finding in found)


def test_the_retired_helper_rule_follows_the_chain_not_the_file_number(tmp_path: Path) -> None:
    """Fails when a revision is judged by its file number: a low-numbered file chained after 0480 must be reported,
    and a high-numbered file that 0480 descends from must not."""
    cut_over = "0480_drop_legacy_lifecycle_columns"
    found = _retired_helper_findings(
        tmp_path,
        {
            "0490_early.py": _revision("0490_early", "0470_x", "from migrations import model_retirement"),
            f"{cut_over}.py": _revision(cut_over, "0490_early"),
            "0475_late.py": _revision("0475_late", cut_over, "from migrations import model_retirement"),
        },
    )

    assert found == [("agentflow_core/migrations/versions/0475_late.py", 5, mig.RETIRED_HELPER)]


def test_the_repository_revisions_pass() -> None:
    assert core.collect(Repo(), list(RULES.values())) == []


def test_helpers_are_linted_for_live_imports_and_runner_modules_are_not(tmp_path: Path) -> None:
    migrations = tmp_path / "agentflow_core" / "migrations"
    (migrations / "versions").mkdir(parents=True)
    (migrations / "frozen_v1.py").write_text("import json\n", encoding="utf-8")
    (migrations / "leaky_v1.py").write_text(
        "def f():\n    from agentflow_core.knowledge import chunking\n    return chunking\n", encoding="utf-8"
    )
    for runner in mig.RUNNER_MODULES:
        (migrations / runner).write_text("from agentflow_core.config.settings import settings\n", encoding="utf-8")

    assert _findings(Repo(tmp_path)) == [("agentflow_core/migrations/leaky_v1.py", 2, "MIG-5/imports")]


def test_no_revision_above_the_watermark_carries_a_legacy_pragma() -> None:
    repo = Repo()
    marked = [
        path
        for path in repo.files(mig.SCOPE)
        if mig.above_watermark(path) and "migration-lint:" in repo.source(path).source
    ]
    assert marked == []


def test_irreversible_migration_requires_a_reason() -> None:
    assert "cannot be downgraded: drops data" in str(IrreversibleMigration("drops data"))
    with pytest.raises(ValueError, match="reason"):
        IrreversibleMigration("  ")


@pytest.mark.parametrize(
    ("name", "statement"),
    [
        ("Bad-Name", "CREATE INDEX CONCURRENTLY Bad-Name ON t (id)"),
        ("ix_t", "CREATE INDEX ix_t ON t (id)"),
        ("ix_t", "CREATE INDEX CONCURRENTLY ix_other ON t (id)"),
    ],
)
def test_online_index_helper_rejects_unsafe_input_before_touching_the_database(name: str, statement: str) -> None:
    with pytest.raises(ValueError):
        create_index_concurrently(name, statement)


def test_online_index_drop_validates_the_name() -> None:
    with pytest.raises(ValueError):
        drop_index_concurrently("x; DROP TABLE users")
