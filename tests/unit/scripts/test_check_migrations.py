from pathlib import Path
import textwrap

import pytest

from migrations.irreversible import IrreversibleMigration
from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently
from scripts import check_migrations

_GOOD = '''
"""Add widget flags."""

from alembic import op
import sqlalchemy as sa

from migrations import online_index_v1
from migrations.irreversible import IrreversibleMigration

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


def _revision(tmp_path: Path, body: str, name: str = "0454_widget_flags.py") -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _rules(path: Path) -> list[str]:
    return [finding.rule for finding in check_migrations.lint_file(path)]


def test_a_well_formed_revision_passes(tmp_path: Path) -> None:
    assert _rules(_revision(tmp_path, _GOOD)) == []


@pytest.mark.parametrize(
    ("old", "new", "rule"),
    [
        ('revision = "0454_widget_flags"', 'revision = "0454_other"', "MIG-2/naming"),
        (
            'down_revision = "0453_resource_author"',
            'down_revision = ("0453_a", "0453_b")',
            "MIG-2/naming",
        ),
        (
            '    raise IrreversibleMigration("widgets may hold user data")',
            "    pass",
            "MIG-3/downgrade",
        ),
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
            "from migrations import online_index_v1\nfrom framework.database import models",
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
    assert _rules(_revision(tmp_path, _GOOD.replace(old, new))) == [rule]


def test_function_local_imports_of_live_code_are_reported(tmp_path: Path) -> None:
    body = _GOOD.replace(
        "def upgrade() -> None:\n",
        "def upgrade() -> None:\n    from config import settings  # noqa: F401\n",
    )
    assert _rules(_revision(tmp_path, body)) == ["MIG-5/imports"]


def test_a_pragma_with_a_reason_allows_one_rule_on_its_line(tmp_path: Path) -> None:
    allowed = (
        '    op.execute("UPDATE kb_chunks SET x = 1")  # migration-lint: allow MIG-5/hot-table table is empty here'
    )
    body = _GOOD.replace('    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")', allowed)
    assert _rules(_revision(tmp_path, body)) == []

    no_reason = allowed.split(" table is empty")[0]
    body = _GOOD.replace('    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")', no_reason)
    assert _rules(_revision(tmp_path, body)) == ["MIG-5/hot-table"]


def test_file_names_must_be_numbered_slugs(tmp_path: Path) -> None:
    body = _GOOD.replace('revision = "0454_widget_flags"', 'revision = "0454_Widget"')
    assert "MIG-2/naming" in _rules(_revision(tmp_path, body, name="0454_Widget.py"))


def test_history_at_or_below_the_watermark_is_not_linted(tmp_path: Path) -> None:
    versions = tmp_path / "versions"
    versions.mkdir()
    _revision(versions, _GOOD.replace("    raise IrreversibleMigration", "    pass  #"), name="0453_old.py")
    _revision(versions, _GOOD.replace("0454_widget_flags", "0455_a"), name="0455_a.py")
    _revision(versions, _GOOD.replace("0454_widget_flags", "0455_b"), name="0455_b.py")

    findings = check_migrations.lint_tree(versions, root=tmp_path)

    assert [(f.path, f.rule) for f in findings] == [("versions/0455_b.py", "MIG-2/naming")]


def test_the_repository_revisions_pass() -> None:
    assert check_migrations.lint_tree() == []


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
