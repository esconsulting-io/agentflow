"""MIG-6 (rules/mig_6_stable_contract.py): drops checked against the latest stable tag, and incompatible reasons.

The whole-repo rules run against a throwaway git repository with tagged releases, so the tag lookup, ``git show`` and
the branch diff are the real ones. The ``release_history`` test replays #3276's revision 0480 against the real
v0.8.0 tag; CI runs it in the lint job, whose checkout has every tag (the test jobs' shallow checkouts have none).
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import textwrap

import pytest

from rules import mig_6_stable_contract as mig6
from rules.engine import core
from rules.engine.repo import ROOT, Repo

RULES = list(mig6.RULES)
MODELS = "agentflow_core/database/migration_models.py"

_MODELS_V1 = """
from sqlalchemy import Boolean, Column, Integer, String
from sqlalchemy.orm import Mapped, mapped_column


class Base:
    pass


class ArchivableMixin:
    archived_note = Column(String)


class Widget(ArchivableMixin, Base):
    __tablename__ = "widgets"

    id = Column(Integer, primary_key=True)
    legacy_flag = Column(Boolean)
    renamed_attr = Column("db_name", String)
    title: Mapped[str] = mapped_column(String)
    owner: Mapped[int]


class Gadget(Base):
    __tablename__ = "gadgets"

    id = Column(Integer, primary_key=True)
"""

_CONTRACT = """
def _migration_table(name, reason):
    return (name, reason)


def _migration_column(table_name, name, reason):
    return (table_name, name, reason)


EXTERNALLY_OWNED_OBJECTS = (
    _migration_table("raw_events", "raw-SQL storage"),
    _migration_column("gadgets", "search_vector", "generated column"),
)
"""


def _revision(number: str, body: str, *, compatible: str = "True", extra: str = "") -> str:
    upgrade = textwrap.indent(textwrap.dedent(body).strip(), "    ")
    return "\n".join(
        [
            '"""Test revision."""',
            "",
            "from alembic import op",
            "",
            f'revision = "{number}_change"',
            'down_revision = "0499_previous"',
            "branch_labels = None",
            "depends_on = None",
            f"backward_compatible = {compatible}",
            extra,
            "",
            "",
            "def upgrade() -> None:",
            upgrade,
            "",
            "",
            "def downgrade() -> None:",
            '    op.drop_table("widgets")',
            "",
        ]
    )


class GitTree:
    """A git repository with a ``main`` branch, release tags and a feature branch off ``main``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.write(MODELS, _MODELS_V1)
        self.write(mig6.CONTRACT, _CONTRACT)
        self.commit("v1 models")
        self.git("tag", "v1.0.0")

    def git(self, *args: str) -> str:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True, check=True, env=env).stdout

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text), encoding="utf-8")

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def branch(self) -> None:
        self.git("checkout", "-q", "-b", "feature")

    def add_revision(self, number: str, body: str, **kwargs: str) -> str:
        path = f"{mig6.VERSIONS}/{number}_change.py"
        self.write(path, _revision(number, body, **kwargs))
        return path

    def findings(self) -> list[tuple[str, str, int, str]]:
        mig6.stable_schema.cache_clear()
        found = core.collect(Repo(self.root), RULES)
        return sorted((f.rule, f.path, f.line, f.message) for f in found)


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitTree:
    monkeypatch.setenv("RULES_BASE_REF", "main")
    return GitTree(tmp_path)


# ------------------------------------------------------------------------------- MIG-6/drop-before-stable


def test_a_drop_of_a_column_the_stable_release_still_maps_fails(tree: GitTree) -> None:
    tree.branch()
    path = tree.add_revision("0500", 'op.drop_column("widgets", "legacy_flag")')

    found = tree.findings()

    assert [(rule, p) for rule, p, _, _ in found] == [(mig6.DROP, path)]
    message = found[0][3]
    assert "widgets.legacy_flag" in message
    assert "v1.0.0" in message
    assert "after a stable release that no longer maps it" in message


def test_a_drop_after_the_stable_release_unmapped_the_column_passes(tree: GitTree) -> None:
    tree.write(MODELS, _MODELS_V1.replace("    legacy_flag = Column(Boolean)\n", ""))
    tree.commit("stop mapping legacy_flag")
    tree.git("tag", "v1.1.0")
    tree.branch()
    tree.add_revision("0500", 'op.drop_column("widgets", "legacy_flag")')

    assert tree.findings() == []


_UNMAP_LEGACY_FLAG = _MODELS_V1.replace("    legacy_flag = Column(Boolean)\n", "")
_PARENT = f"{mig6.VERSIONS}/0499_previous.py"
_PARENT_SOURCE = 'revision = "0499_previous"\ndown_revision = None\nbackward_compatible = True\n'
_RETIRED_FLAG_CONTRACT = """
EXTERNALLY_OWNED_OBJECTS = (
    ExternallyOwnedObject("column", "widgets", "legacy_flag", "retired", "rolling compatibility"),
)
"""
_DROP_LEGACY_FLAG = 'op.drop_column("widgets", "legacy_flag")'


def test_compatible_after_a_revision_merged_once_unmapped_passes_while_the_stable_tag_still_maps(
    tree: GitTree,
) -> None:
    tree.write(MODELS, _UNMAP_LEGACY_FLAG)
    tree.commit("stop mapping legacy_flag")
    tree.write(_PARENT, _PARENT_SOURCE)
    tree.write(mig6.CONTRACT, _RETIRED_FLAG_CONTRACT)
    tree.commit("a later revision")
    tree.branch()
    tree.add_revision("0500", _DROP_LEGACY_FLAG, extra='compatible_after = "0499_previous"')

    assert tree.findings() == []


def test_compatible_after_a_revision_that_predates_the_unmapping_fails(tree: GitTree) -> None:
    tree.write(_PARENT, _PARENT_SOURCE)
    tree.write(mig6.CONTRACT, _RETIRED_FLAG_CONTRACT)
    tree.commit("a revision while legacy_flag is still mapped")
    tree.write(MODELS, _UNMAP_LEGACY_FLAG)
    tree.commit("stop mapping legacy_flag")
    tree.branch()
    path = tree.add_revision("0500", _DROP_LEGACY_FLAG, extra='compatible_after = "0499_previous"')

    found = tree.findings()

    assert [(rule, p) for rule, p, _, _ in found] == [(mig6.DROP, path)]
    assert "widgets.legacy_flag" in found[0][3]
    assert "compatible_after revision 0499_previous" in found[0][3]


_SQL_MANAGED_SHAPES = """
import sqlalchemy as sa

RETIRED_TABLES: dict[str, str] = {RETIRED}


def declare(metadata):
    sa.Table("old_rollups", metadata, sa.Column("id", sa.Integer, primary_key=True))
"""
_DROP_OLD_ROLLUPS = 'op.drop_table("old_rollups")'


def _sql_managed(*, retired: bool) -> str:
    entries = '{"old_rollups": "retired: no reader or writer"}' if retired else "{}"
    return _SQL_MANAGED_SHAPES.replace("{RETIRED}", entries)


def test_a_drop_of_a_retired_table_shape_passes(tree: GitTree) -> None:
    tree.write(mig6.SQL_MANAGED, _sql_managed(retired=True))
    tree.commit("retire old_rollups")
    tree.write(_PARENT, _PARENT_SOURCE)
    tree.commit("a later revision")
    tree.branch()
    tree.add_revision("0500", _DROP_OLD_ROLLUPS, extra='compatible_after = "0499_previous"')

    assert tree.findings() == []


def test_a_drop_of_a_table_shape_that_is_not_retired_fails(tree: GitTree) -> None:
    tree.write(mig6.SQL_MANAGED, _sql_managed(retired=False))
    tree.commit("declare old_rollups with sa.Table")
    tree.write(_PARENT, _PARENT_SOURCE)
    tree.commit("a later revision")
    tree.branch()
    path = tree.add_revision("0500", _DROP_OLD_ROLLUPS, extra='compatible_after = "0499_previous"')

    found = tree.findings()

    assert [(rule, p) for rule, p, _, _ in found] == [(mig6.DROP, path)]
    assert "table old_rollups" in found[0][3]
    assert "its ORM models" in found[0][3]


def test_a_retired_table_an_orm_class_still_names_fails(tree: GitTree) -> None:
    tree.write(mig6.SQL_MANAGED, _sql_managed(retired=True).replace("old_rollups", "gadgets"))
    tree.commit("list gadgets as retired while Gadget still maps it")
    tree.write(_PARENT, _PARENT_SOURCE)
    tree.commit("a later revision")
    tree.branch()
    path = tree.add_revision("0500", 'op.drop_table("gadgets")', extra='compatible_after = "0499_previous"')

    assert [(rule, p) for rule, p, _, _ in tree.findings()] == [(mig6.DROP, path)]


def test_a_retired_table_the_schema_contract_lists_fails(tree: GitTree) -> None:
    tree.write(mig6.SQL_MANAGED, _sql_managed(retired=True).replace("old_rollups", "raw_events"))
    tree.commit("list raw_events as retired while the contract registers it")
    tree.write(_PARENT, _PARENT_SOURCE)
    tree.commit("a later revision")
    tree.branch()
    path = tree.add_revision("0500", 'op.drop_table("raw_events")', extra='compatible_after = "0499_previous"')

    found = tree.findings()

    assert [(rule, p) for rule, p, _, _ in found] == [(mig6.DROP, path)]
    assert mig6.CONTRACT in found[0][3]


@pytest.mark.parametrize(
    ("declaration", "on_branch", "message"),
    [
        pytest.param('compatible_after = "0400_unknown"', False, "is not a revision", id="unknown"),
        pytest.param("compatible_after = PARENT", False, "string literal", id="not-a-literal"),
        pytest.param('compatible_after = "0499_previous"', True, "is added by this branch", id="same-branch"),
        pytest.param('compatible_after = "0498_elsewhere"', False, "not an ancestor", id="not-an-ancestor"),
    ],
)
def test_a_compatible_after_the_rule_cannot_trust_fails(
    tree: GitTree, declaration: str, on_branch: bool, message: str
) -> None:
    tree.write(MODELS, _UNMAP_LEGACY_FLAG)
    tree.write(f"{mig6.VERSIONS}/0498_elsewhere.py", 'revision = "0498_elsewhere"\ndown_revision = None\n')
    if not on_branch:
        tree.write(_PARENT, _PARENT_SOURCE)
    tree.commit("stop mapping legacy_flag")
    tree.branch()
    if on_branch:
        tree.write(_PARENT, _PARENT_SOURCE)
    path = tree.add_revision("0500", _DROP_LEGACY_FLAG, extra=declaration)

    found = tree.findings()

    assert [(rule, p) for rule, p, _, _ in found] == [(mig6.DROP, path)]
    assert message in found[0][3]


def test_a_pre_release_tag_is_not_the_stable_release(tree: GitTree) -> None:
    tree.write(MODELS, _MODELS_V1.replace("    legacy_flag = Column(Boolean)\n", ""))
    tree.commit("stop mapping legacy_flag")
    tree.git("tag", "v1.1.0rc1")
    tree.git("tag", "v1.1.0.dev1")
    tree.branch()
    tree.add_revision("0500", 'op.drop_column("widgets", "legacy_flag")')

    found = tree.findings()

    assert len(found) == 1
    assert "v1.0.0" in found[0][3]


@pytest.mark.parametrize(
    ("body", "label"),
    [
        pytest.param('op.drop_table("gadgets")', "table gadgets", id="op-drop-table"),
        pytest.param('op.execute("DROP TABLE IF EXISTS public.gadgets")', "table gadgets", id="sql-drop-table"),
        pytest.param('op.rename_table("gadgets", "devices")', "table gadgets", id="rename-table"),
        pytest.param(
            'op.execute("ALTER TABLE widgets DROP COLUMN IF EXISTS archived_note")',
            "widgets.archived_note",
            id="mixin-column",
        ),
        pytest.param('op.drop_column("widgets", "db_name")', "widgets.db_name", id="explicit-column-name"),
        pytest.param('op.drop_column("widgets", "owner")', "widgets.owner", id="bare-mapped-annotation"),
        pytest.param(
            'op.alter_column("widgets", "title", new_column_name="headline")', "widgets.title", id="rename-column"
        ),
        pytest.param(
            'with op.batch_alter_table("widgets") as batch_op:\n    batch_op.drop_column("legacy_flag")',
            "widgets.legacy_flag",
            id="batch-alter",
        ),
        pytest.param('op.drop_table("raw_events")', "table raw_events", id="contract-table"),
        pytest.param('op.drop_column("gadgets", "search_vector")', "gadgets.search_vector", id="contract-column"),
    ],
)
def test_every_drop_form_is_checked(tree: GitTree, body: str, label: str) -> None:
    tree.branch()
    tree.add_revision("0500", body)

    messages = [message for _, _, _, message in tree.findings()]

    assert len(messages) == 1
    assert f"drops {label}," in messages[0]


def test_drops_resolved_through_loops_over_module_tuples_are_checked(tree: GitTree) -> None:
    tree.branch()
    tree.add_revision(
        "0500",
        """
        for table, column, _type in _PAIRS:
            op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}, DROP CONSTRAINT ck_{column}")
        """,
        extra=(
            "import sqlalchemy as sa\n"
            '_PAIRS = (("widgets", "legacy_flag", sa.Boolean()), ("gadgets", "unmapped", sa.Text()))'
        ),
    )

    found = tree.findings()

    assert [message.split(",")[0] for _, _, _, message in found] == ["drops widgets.legacy_flag"]


def test_a_drop_whose_name_cannot_be_read_fails(tree: GitTree) -> None:
    tree.branch()
    tree.add_revision("0500", 'op.drop_column("widgets", compute_name())')

    found = tree.findings()

    assert len(found) == 1
    assert "cannot read statically" in found[0][3]


def test_drops_that_are_not_drops_and_downgrades_pass(tree: GitTree) -> None:
    tree.branch()
    tree.add_revision(
        "0500",
        """
        op.execute("ALTER TABLE widgets DROP CONSTRAINT ck_widgets_flag")
        op.execute("ALTER TABLE widgets ALTER COLUMN title DROP DEFAULT, ALTER COLUMN title DROP NOT NULL")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_widgets_legacy_flag")
        op.execute("DROP TRIGGER IF EXISTS widgets_sync ON widgets")
        op.drop_constraint("ck_widgets_flag", "widgets", type_="check")
        op.create_table("devices")
        op.drop_table("devices")
        """,
    )

    assert tree.findings() == []  # the downgrade's op.drop_table("widgets") is not read


def test_merged_revisions_are_exempt(tree: GitTree) -> None:
    tree.add_revision("0500", 'op.drop_column("widgets", "legacy_flag")', compatible="False")
    tree.commit("already merged")
    tree.branch()

    assert tree.findings() == []


def test_a_missing_stable_tag_fails_instead_of_skipping(tree: GitTree) -> None:
    tree.git("tag", "-d", "v1.0.0")
    tree.branch()
    tree.add_revision("0500", 'op.drop_column("widgets", "legacy_flag")')

    found = tree.findings()

    assert len(found) == 1
    assert found[0][0] == mig6.DROP
    assert "cannot check against the stable release" in found[0][3]


def test_after_the_repository_move_the_legacy_stable_is_read_from_its_main_snapshot(tree: GitTree) -> None:
    # The new repository has the release's tree on main but not its tag; the ledger names the snapshot commit.
    snapshot = tree.git("rev-parse", "v1.0.0^{commit}").strip()
    tree.git("tag", "-d", "v1.0.0")
    entries = [{"tag": "v1.0.0", "main_commit": snapshot}, {"tag": "v0.9.0rc1", "main_commit": None}]
    tree.write(mig6.LEDGER, json.dumps({"repository": "o/legacy", "releases": entries}))
    tree.commit("record legacy releases")
    tree.git("remote", "add", "origin", f"file://{tree.root}")
    tree.branch()
    tree.add_revision("0500", 'op.drop_column("widgets", "legacy_flag")')

    found = tree.findings()

    assert [rule for rule, _, _, _ in found] == [mig6.DROP]
    assert "v1.0.0 still maps" in found[0][3]


def test_a_shallow_clone_without_tags_fetches_the_stable_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RULES_BASE_REF", "main")
    origin = GitTree(tmp_path / "origin")
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--no-tags", "--depth", "1", f"file://{origin.root}", str(clone)],
        check=True,
        capture_output=True,
    )
    tree = GitTree.__new__(GitTree)
    tree.root = clone
    assert tree.git("tag", "--list") == ""
    tree.branch()
    tree.add_revision("0500", 'op.drop_column("widgets", "legacy_flag")')

    found = tree.findings()

    assert len(found) == 1
    assert "v1.0.0 still maps" in found[0][3]
    assert tree.git("tag", "--list").split() == ["v1.0.0"]


# ------------------------------------------------------------------------------ MIG-6/incompatible-reason


def test_an_incompatible_revision_without_a_reason_fails(tree: GitTree) -> None:
    tree.branch()
    path = tree.add_revision("0500", 'op.create_table("devices")', compatible="False")

    assert tree.findings() == [
        (mig6.REASON, path, 9, "backward_compatible = False without a module-level incompatible_reason string")
    ]


def test_an_incompatible_revision_with_an_approved_reason_passes(tree: GitTree) -> None:
    tree.branch()
    tree.add_revision(
        "0500",
        'op.create_table("devices")',
        compatible="False",
        extra=(
            'incompatible_reason = "Repairs rows the previous release corrupts on every write, so no compatible '
            'expand step can exist; approved by tobi"'
        ),
    )

    assert tree.findings() == []


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        pytest.param(
            "Repairs rows the previous release corrupts on every write, so no compatible step can exist",
            "incompatible_reason does not name who approved it",
            id="no-approver",
        ),
        pytest.param("approved by tobi", "incompatible_reason does not explain why", id="no-explanation"),
    ],
)
def test_an_incomplete_reason_fails(tree: GitTree, reason: str, message: str) -> None:
    tree.branch()
    tree.add_revision(
        "0500", 'op.create_table("devices")', compatible="False", extra=f"incompatible_reason = {reason!r}"
    )

    found = tree.findings()

    assert len(found) == 1
    assert found[0][0] == mig6.REASON
    assert message in found[0][3]


# --------------------------------------------------------------------------- #3276 replayed against v0.8.0


_0480 = ROOT / "agentflow_core/migrations/versions/0480_drop_legacy_lifecycle_columns.py"


@pytest.mark.release_history
def test_revision_0480_would_have_failed_against_v0_8_0() -> None:
    tree = ast.parse(_0480.read_text(encoding="utf-8"))
    schema = mig6.stable_schema(ROOT, "v0.8.0")

    drops = list(mig6.drop_findings_for("0480", tree, schema))
    reasons = list(mig6.reason_findings_for("0480", tree))

    dropped = sorted(finding.message.split(",")[0].removeprefix("drops ") for finding in drops)
    assert dropped == [
        "custom_api_integrations.deleted_at",
        "custom_api_integrations.is_active",
        "llm_configurations.deleted_at",
        "llm_configurations.is_active",
        "slack_installations.disabled_at",
        "slack_installations.is_enabled",
    ]
    assert all("v0.8.0 still maps" in finding.message for finding in drops)
    assert [finding.rule for finding in reasons] == [mig6.REASON]


def test_the_real_tree_adds_no_violations() -> None:
    assert core.collect(Repo(ROOT), RULES) == []
