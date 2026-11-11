from __future__ import annotations

import hashlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from framework.database import connection as connection_module
from framework.extensions import AgentFlowExtension, ExtensionMigrationSet
from framework.extensions.migrations import (
    ExtensionMigrationError,
    MigrationPlan,
    MigrationTarget,
    PendingRevision,
    _build_migration_plan,
    alembic_config_for_target,
    build_migration_plan,
    extension_migration_schema,
    pending_revisions,
    run_migration_plan,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _write_revision(
    versions_root: Path,
    revision: str,
    *,
    down_revision: str | None = None,
    compatibility_declaration: str = "backward_compatible = True\n",
) -> None:
    versions_root.mkdir(parents=True, exist_ok=True)
    (versions_root / f"{revision}.py").write_text(
        f'revision = "{revision}"\n'
        f"down_revision = {down_revision!r}\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        f"{compatibility_declaration}\n"
        "def upgrade():\n"
        "    pass\n\n"
        "def downgrade():\n"
        "    pass\n",
        encoding="utf-8",
    )


def _install_descriptor(
    module_name: str,
    extension_id: str,
    versions_root: Path,
    *,
    register=None,
) -> None:
    module = ModuleType(module_name)
    module.extension = AgentFlowExtension(
        id=extension_id,
        version="1.0.0",
        register=register,
        migrations=ExtensionMigrationSet(versions_root=versions_root.resolve()),
    )
    sys.modules[module_name] = module


@pytest.fixture(autouse=True)
def clear_plan_cache():
    _build_migration_plan.cache_clear()
    try:
        yield
    finally:
        _build_migration_plan.cache_clear()


def test_migration_plan_is_core_first_sorted_and_does_not_register_extensions(tmp_path: Path) -> None:
    registrations: list[str] = []
    beta_root = tmp_path / "beta"
    alpha_root = tmp_path / "alpha"
    _write_revision(beta_root, "beta_0001")
    _write_revision(alpha_root, "alpha_0001")
    _install_descriptor("migration_beta", "beta", beta_root, register=lambda: registrations.append("beta"))
    _install_descriptor("migration_alpha", "alpha", alpha_root, register=lambda: registrations.append("alpha"))

    try:
        plan = build_migration_plan(["migration_beta", "migration_alpha"])
    finally:
        sys.modules.pop("migration_beta", None)
        sys.modules.pop("migration_alpha", None)

    assert [target.target_id for target in plan.targets] == ["core", "alpha", "beta"]
    assert [target.head for target in plan.targets[1:]] == ["alpha_0001", "beta_0001"]
    assert plan.targets[0].head in plan.targets[0].known_revisions
    assert [target.known_revisions for target in plan.targets[1:]] == [
        frozenset({"alpha_0001"}),
        frozenset({"beta_0001"}),
    ]
    assert registrations == []


def test_migration_plan_rejects_multi_head_and_wrong_revision_prefix(tmp_path: Path) -> None:
    multi_root = tmp_path / "multi"
    _write_revision(multi_root, "multi_0001")
    _write_revision(multi_root, "multi_0002")
    _install_descriptor("migration_multi", "multi", multi_root)
    try:
        with pytest.raises(ExtensionMigrationError, match="exactly one Alembic head"):
            build_migration_plan(["migration_multi"])
    finally:
        sys.modules.pop("migration_multi", None)

    _build_migration_plan.cache_clear()
    wrong_root = tmp_path / "wrong"
    _write_revision(wrong_root, "customer_0001")
    _install_descriptor("migration_wrong", "wrong", wrong_root)
    try:
        with pytest.raises(ExtensionMigrationError, match="must start with 'wrong_'"):
            build_migration_plan(["migration_wrong"])
    finally:
        sys.modules.pop("migration_wrong", None)


def _single_extension_target(module_name: str, extension_id: str, versions_root: Path) -> MigrationTarget:
    _install_descriptor(module_name, extension_id, versions_root)
    try:
        return build_migration_plan([module_name]).targets[1]
    finally:
        sys.modules.pop(module_name, None)


def test_pending_revisions_follow_upgrade_order_with_declared_compatibility(tmp_path: Path) -> None:
    root = tmp_path / "lineage"
    _write_revision(root, "lineage_0001")
    _write_revision(root, "lineage_0002", down_revision="lineage_0001")
    _write_revision(
        root,
        "lineage_0003",
        down_revision="lineage_0002",
        compatibility_declaration="backward_compatible = False\n",
    )
    target = _single_extension_target("migration_lineage", "lineage", root)

    assert pending_revisions(target, ["lineage_0001"]) == (
        PendingRevision(revision="lineage_0002", backward_compatible=True),
        PendingRevision(revision="lineage_0003", backward_compatible=False),
    )
    assert [pending.revision for pending in pending_revisions(target, [])] == [
        "lineage_0001",
        "lineage_0002",
        "lineage_0003",
    ]
    assert pending_revisions(target, ["lineage_0003"]) == ()


@pytest.mark.parametrize(
    ("declaration", "found"),
    [("", "None"), ("backward_compatible = 1\n", "1"), ("backward_compatible = None\n", "None")],
)
def test_pending_revisions_reject_a_revision_without_a_boolean_declaration(
    tmp_path: Path, declaration: str, found: str
) -> None:
    root = tmp_path / "undeclared"
    _write_revision(root, "undeclared_0001")
    _write_revision(root, "undeclared_0002", down_revision="undeclared_0001", compatibility_declaration=declaration)
    target = _single_extension_target("migration_undeclared", "undeclared", root)

    with pytest.raises(ExtensionMigrationError, match=f"'undeclared_0002' must declare .*found {found}"):
        pending_revisions(target, ["undeclared_0001"])


def test_pending_revisions_reject_a_recorded_revision_the_image_does_not_know(tmp_path: Path) -> None:
    root = tmp_path / "ahead"
    _write_revision(root, "ahead_0001")
    target = _single_extension_target("migration_ahead", "ahead", root)

    with pytest.raises(ExtensionMigrationError, match="cannot plan an upgrade from \\['ahead_0002'\\]"):
        pending_revisions(target, ["ahead_0002"])


def test_migration_plan_rejects_shared_versions_root(tmp_path: Path) -> None:
    shared_root = tmp_path / "shared"
    _write_revision(shared_root, "first_0001")
    _install_descriptor("migration_first", "first", shared_root)
    _install_descriptor("migration_second", "second", shared_root)
    try:
        with pytest.raises(ExtensionMigrationError, match="share migration root"):
            build_migration_plan(["migration_first", "migration_second"])
    finally:
        sys.modules.pop("migration_first", None)
        sys.modules.pop("migration_second", None)


def test_extension_schema_and_alembic_config_are_deterministic_and_isolated(tmp_path: Path) -> None:
    extension_id = "customer-extension-with-a-name-that-is-longer-than-postgresql-identifiers-allow"
    schema = extension_migration_schema(extension_id)
    assert schema == extension_migration_schema(extension_id)
    assert schema == f"agentflow_ext_{hashlib.sha256(extension_id.encode('utf-8')).hexdigest()[:49]}"
    assert len(schema) == 63
    assert schema != extension_migration_schema(f"{extension_id}-different-suffix")

    versions_root = tmp_path / "versions"
    versions_root.mkdir()
    target = MigrationTarget(
        target_id=extension_id,
        head="customer_extension_0001",
        versions_root=versions_root,
        version_table_schema=schema,
    )
    config = alembic_config_for_target(target, database_url="postgresql://user:p%21@db/customer")
    assert config.get_main_option("version_locations") == str(versions_root)
    assert config.attributes["version_table_schema"] == schema
    assert config.attributes["database_url"] == "postgresql://user:p%21@db/customer"

    with pytest.raises(ValueError, match="lowercase kebab-case"):
        extension_migration_schema("Customer Extension")


def test_migration_target_rejects_noncanonical_schema(tmp_path: Path) -> None:
    with pytest.raises(ExtensionMigrationError, match="canonical derived value"):
        MigrationTarget(
            target_id="customer",
            head="customer_0001",
            versions_root=tmp_path.resolve(),
            version_table_schema='customer"; DROP SCHEMA public; --',
        )


def test_migration_plan_stops_before_later_extensions_on_failure(tmp_path: Path, monkeypatch) -> None:
    alpha_root = tmp_path / "alpha"
    beta_root = tmp_path / "beta"
    _write_revision(alpha_root, "alpha_0001")
    _write_revision(beta_root, "beta_0001")
    _install_descriptor("migration_stop_alpha", "alpha", alpha_root)
    _install_descriptor("migration_stop_beta", "beta", beta_root)
    calls: list[str] = []

    def upgrade(config, revision: str) -> None:
        target_id = str(config.attributes.get("extension_id", "core"))
        calls.append(target_id)
        assert revision == "head"
        if target_id == "alpha":
            raise RuntimeError("alpha migration failed")

    monkeypatch.setattr("framework.extensions.migrations.command.upgrade", upgrade)
    try:
        with pytest.raises(RuntimeError, match="alpha migration failed"):
            run_migration_plan(
                database_url="postgresql://user:pass@db/customer",
                module_names=["migration_stop_beta", "migration_stop_alpha"],
            )
    finally:
        sys.modules.pop("migration_stop_alpha", None)
        sys.modules.pop("migration_stop_beta", None)

    assert calls == ["core", "alpha"]


class _ReadinessResult:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def fetchall(self) -> list[SimpleNamespace]:
        return self._rows


class _ReadinessSession:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def execute(self, statement):
        self.statements.append(str(statement))
        return _ReadinessResult(self.rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(("include_extension_head", "expected"), ((True, True), (False, False)))
async def test_readiness_checks_all_lineages_in_one_query(
    monkeypatch, include_extension_head: bool, expected: bool
) -> None:
    schema = extension_migration_schema("customer")
    plan = MigrationPlan(
        targets=(
            MigrationTarget(target_id="core", head="core_head", known_revisions=frozenset({"core_old", "core_head"})),
            MigrationTarget(
                target_id="customer",
                head="customer_0001",
                versions_root=Path("/extension/versions"),
                version_table_schema=schema,
                known_revisions=frozenset({"customer_0001"}),
            ),
        )
    )
    rows = [SimpleNamespace(target_index=0, version_num="core_head")]
    if include_extension_head:
        rows.append(SimpleNamespace(target_index=1, version_num="customer_0001"))
    session = _ReadinessSession(rows)
    database = SimpleNamespace(async_session_factory=lambda: session)
    monkeypatch.setattr(connection_module, "build_migration_plan", lambda: plan)

    async def readiness_database():
        return database

    monkeypatch.setattr(connection_module, "_readiness_database", readiness_database)

    assert await connection_module.check_migrations_current() is expected
    assert len(session.statements) == 1
    assert f'"{schema}"."alembic_version"' in session.statements[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("applied_head", "expected"),
    (("core_head", True), ("future_head", True), ("core_old", False)),
)
async def test_readiness_accepts_newer_unknown_head_but_rejects_known_old_head(
    monkeypatch: pytest.MonkeyPatch,
    applied_head: str,
    expected: bool,
) -> None:
    plan = MigrationPlan(
        targets=(
            MigrationTarget(
                target_id="core",
                head="core_head",
                known_revisions=frozenset({"core_old", "core_head"}),
            ),
        )
    )
    session = _ReadinessSession([SimpleNamespace(target_index=0, version_num=applied_head)])
    database = SimpleNamespace(async_session_factory=lambda: session)
    monkeypatch.setattr(connection_module, "build_migration_plan", lambda: plan)

    async def readiness_database():
        return database

    monkeypatch.setattr(connection_module, "_readiness_database", readiness_database)

    assert await connection_module.check_migrations_current() is expected
