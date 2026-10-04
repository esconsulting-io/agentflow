from __future__ import annotations

from contextlib import contextmanager

import pytest

from framework.extensions.migrations import MigrationPlan, MigrationTarget, extension_migration_schema
from scripts.audit_tenant_migration_heads import (
    audit_tenant_heads,
    classify_target_state,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _core_plan() -> MigrationPlan:
    return MigrationPlan(
        targets=(
            MigrationTarget(
                target_id="core",
                head="core_head",
                known_revisions=frozenset({"core_old", "core_head"}),
            ),
        )
    )


@pytest.mark.parametrize(
    ("applied", "expected"),
    [
        (["core_head"], "current"),
        (["core_old"], "behind"),
        (["unknown-revision"], "divergent"),
        ([], "unversioned"),
    ],
)
def test_target_revision_classification_covers_every_state(applied: list[str], expected: str) -> None:
    assert classify_target_state(_core_plan().targets[0], applied) == expected


class _Cursor:
    def __init__(self, revisions: list[str] | None):
        self.revisions = revisions
        self.rows: list[tuple[str | None]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[str] | None = None) -> None:
        if sql == "SELECT to_regclass(%s)":
            assert params == ("alembic_version",)
            self.rows = [("alembic_version" if self.revisions is not None else None,)]
            return
        assert sql == "SELECT version_num FROM alembic_version ORDER BY version_num"
        self.rows = [(revision,) for revision in self.revisions or []]

    def fetchone(self) -> tuple[str | None] | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple[str | None]]:
        return self.rows


class _Connection:
    def __init__(self, revisions: list[str] | None):
        self.revisions = revisions

    def cursor(self) -> _Cursor:
        return _Cursor(self.revisions)


def test_auditor_reports_every_tenant_and_fails_on_unreachable_or_behind() -> None:
    revisions = {
        "current": ["core_head"],
        "behind": ["core_old"],
    }

    @contextmanager
    def connector(tenant: str, _env: object):
        if tenant == "unreachable":
            raise RuntimeError("postgresql://user:secret@private.example/internal unavailable")
        yield _Connection(revisions[tenant])

    report = audit_tenant_heads(
        ["current", "behind", "unreachable"],
        env={},
        connector=connector,
        migration_plan=_core_plan(),
    )

    assert report["ok"] is False
    assert report["summary"] == {
        "current": 1,
        "behind": 1,
        "divergent": 0,
        "unversioned": 0,
        "unreachable": 1,
    }
    assert [item["tenant"] for item in report["tenants"]] == ["current", "behind", "unreachable"]
    unreachable = report["tenants"][2]
    assert "secret" not in unreachable["error"]
    assert "private.example" not in unreachable["error"]


def test_auditor_rejects_an_empty_tenant_set() -> None:
    report = audit_tenant_heads([], migration_plan=_core_plan())

    assert report["ok"] is False
    assert report["tenant_count"] == 0
    assert report["error"] == "No active tenant databases were resolved"


def test_auditor_requires_configured_extension_head(tmp_path) -> None:
    schema = extension_migration_schema("customer")
    plan = MigrationPlan(
        targets=(
            MigrationTarget(target_id="core", head="core_head", known_revisions=frozenset({"core_head"})),
            MigrationTarget(
                target_id="customer",
                head="customer_head",
                versions_root=tmp_path,
                version_table_schema=schema,
                known_revisions=frozenset({"customer_old", "customer_head"}),
            ),
        )
    )

    class Cursor:
        rows: list[tuple[str | None]] = []

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: tuple[str] | None = None) -> None:
            if sql == "SELECT to_regclass(%s)":
                assert params is not None
                self.rows = [(None if schema in params[0] else "alembic_version",)]
                return
            self.rows = [("core_head",)]

        def fetchone(self) -> tuple[str | None] | None:
            return self.rows[0] if self.rows else None

        def fetchall(self) -> list[tuple[str | None]]:
            return self.rows

    class Connection:
        def cursor(self) -> Cursor:
            return Cursor()

    @contextmanager
    def connector(_tenant: str, _env: object):
        yield Connection()

    report = audit_tenant_heads(["tenant-a"], env={}, connector=connector, migration_plan=plan)

    assert report["ok"] is False
    assert report["tenants"][0]["state"] == "unversioned"
    assert report["tenants"][0]["targets"][1] == {
        "target_id": "customer",
        "state": "unversioned",
        "applied_revisions": [],
        "expected_head": "customer_head",
    }
