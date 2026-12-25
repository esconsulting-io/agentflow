from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
import uuid

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = PROJECT_ROOT / "agentflow_core" / "scripts" / "audit_kb_icon_migration.py"
SPEC = importlib.util.spec_from_file_location("audit_kb_icon_migration", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
audit_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit_module)


class _Revision:
    def __init__(self, revision: str, down_revision: str | tuple[str, ...] | None) -> None:
        self.revision = revision
        self.down_revision = down_revision


class _Script:
    def __init__(self, revisions: dict[str, _Revision]) -> None:
        self._revisions = revisions

    def get_revision(self, revision: str) -> _Revision | None:
        return self._revisions.get(revision)


class _Cursor:
    def __init__(self, rows_by_statement: dict[str, list[tuple[Any, ...]]], statements: list[str]) -> None:
        self._rows_by_statement = rows_by_statement
        self._statements = statements
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, statement: str) -> None:
        self._statements.append(statement)
        if "alembic_version" in statement:
            self._rows = self._rows_by_statement["versions"]
        else:
            self._rows = self._rows_by_statement["icons"]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _Connection:
    def __init__(self, rows_by_statement: dict[str, list[tuple[Any, ...]]], statements: list[str]) -> None:
        self._rows_by_statement = rows_by_statement
        self._statements = statements

    def cursor(self) -> _Cursor:
        return _Cursor(self._rows_by_statement, self._statements)

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


class _Connector:
    def __init__(self, rows_by_statement: dict[str, list[tuple[Any, ...]]]) -> None:
        self.rows_by_statement = rows_by_statement
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.statements: list[str] = []

    def __call__(self, tenant: str, env: dict[str, str]) -> _Connection:
        self.calls.append((tenant, env))
        return _Connection(self.rows_by_statement, self.statements)


def _script(*, current: str = audit_module.REQUIRED_MIGRATION) -> _Script:
    revisions = {
        audit_module.REQUIRED_MIGRATION: _Revision(audit_module.REQUIRED_MIGRATION, "0127"),
        "0127": _Revision("0127", None),
    }
    if current not in revisions:
        revisions[current] = _Revision(current, audit_module.REQUIRED_MIGRATION)
    return _Script(revisions)


def test_audit_reports_unsupported_persisted_icons_and_uses_only_selects() -> None:
    valid_id = str(uuid.uuid4())
    legacy_id = str(uuid.uuid4())
    object_id = str(uuid.uuid4())
    connector = _Connector(
        {
            "versions": [(audit_module.REQUIRED_MIGRATION,)],
            "icons": [
                (valid_id, "Valid", '"book"', "string"),
                (legacy_id, "Legacy", '"book-open"', "string"),
                (object_id, "Object", '{"legacy": true}', "object"),
            ],
        }
    )

    report = audit_module.audit_tenants(["tenant-a"], env={"TEST": "1"}, connector=connector, script=_script())

    assert report["ok"] is False
    assert report["tenants"][0]["migration_0128_covered"] is True
    assert [item["knowledge_base_id"] for item in report["tenants"][0]["unsupported_icons"]] == [
        legacy_id,
        object_id,
    ]
    assert len(connector.calls) == 2
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in connector.statements)


def test_audit_accepts_every_canonical_migration_target() -> None:
    migration = importlib.import_module("agentflow_core.migrations.versions.0128_canonical_ui_icon_keys")
    target_icons = sorted(set(migration._ICON_RENAMES.values()))
    connector = _Connector(
        {
            "versions": [(audit_module.REQUIRED_MIGRATION,)],
            "icons": [(str(uuid.uuid4()), icon, json.dumps(icon), "string") for icon in target_icons],
        }
    )

    report = audit_module.audit_tenants(["tenant-a"], connector=connector, script=_script())

    assert report["ok"] is True
    assert report["tenants"][0]["unsupported_icons"] == []


def test_audit_accepts_a_descendant_revision() -> None:
    connector = _Connector(
        {
            "versions": [("0130",)],
            "icons": [("kb-valid", "Valid", '"circle_stack"', "string")],
        }
    )
    script = _script(current="0130")
    script._revisions["0130"] = _Revision("0130", audit_module.REQUIRED_MIGRATION)

    report = audit_module.audit_tenants(["tenant-a"], connector=connector, script=script)

    assert report["ok"] is True
    assert report["tenants"][0]["applied_revisions"] == ["0130"]


def test_audit_accepts_any_applied_head_covering_migration() -> None:
    connector = _Connector(
        {
            "versions": [("0130",), ("0140",)],
            "icons": [(str(uuid.uuid4()), "Valid", '"book"', "string")],
        }
    )
    script = _script(current="0130")
    script._revisions["0130"] = _Revision("0130", audit_module.REQUIRED_MIGRATION)
    script._revisions["0140"] = _Revision("0140", "unrelated-base")
    script._revisions["unrelated-base"] = _Revision("unrelated-base", None)

    report = audit_module.audit_tenants(["tenant-a"], connector=connector, script=script)

    assert report["ok"] is True
    assert report["tenants"][0]["migration_0128_covered"] is True
    assert report["tenants"][0]["applied_revisions"] == ["0130", "0140"]


def test_audit_accepts_merge_revision_with_migration_parent() -> None:
    connector = _Connector(
        {
            "versions": [("0140",)],
            "icons": [(str(uuid.uuid4()), "Valid", '"book"', "string")],
        }
    )
    script = _script(current="0140")
    script._revisions["0140"] = _Revision("0140", (audit_module.REQUIRED_MIGRATION, "unrelated-base"))
    script._revisions["unrelated-base"] = _Revision("unrelated-base", None)

    report = audit_module.audit_tenants(["tenant-a"], connector=connector, script=script)

    assert report["ok"] is True
    assert report["tenants"][0]["migration_0128_covered"] is True


def test_audit_reports_unknown_applied_revision_as_uncovered() -> None:
    connector = _Connector(
        {
            "versions": [("revision-not-in-this-checkout",)],
            "icons": [(str(uuid.uuid4()), "Valid", '"book"', "string")],
        }
    )

    report = audit_module.audit_tenants(["tenant-a"], connector=connector, script=_script())

    assert report["ok"] is False
    assert report["tenants"][0]["migration_0128_covered"] is False
    assert report["tenants"][0]["errors"][0]["check"] == "migration"


def test_audit_fails_loudly_when_no_tenants_are_resolved() -> None:
    report = audit_module.audit_tenants([])

    assert report["ok"] is False
    assert report["issues"] == [{"check": "tenant_discovery", "message": "No active tenant databases were resolved"}]


def test_audit_reports_tenant_connection_failures() -> None:
    def connector(_tenant: str, _env: dict[str, str]) -> Any:
        raise RuntimeError("database unavailable password=supersecret")

    report = audit_module.audit_tenants(["tenant-a"], connector=connector, script=_script())

    assert report["ok"] is False
    assert {issue["check"] for issue in report["issues"]} == {"migration", "kb_icon_values"}
    assert all("database unavailable" in issue["message"] for issue in report["issues"])
    assert all("supersecret" not in issue["message"] for issue in report["issues"])
    assert all("password=[REDACTED]" in issue["message"] for issue in report["issues"])


def test_default_connector_enforces_postgres_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def connect(database_url: str, **kwargs: str) -> object:
        calls.append((database_url, kwargs))
        return object()

    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))

    audit_module._default_tenant_connector("tenant-a", {"DATABASE_URL": "postgresql://db.example/root"})

    assert calls == [("postgresql://db.example/tenant-a", {"options": "-c default_transaction_read_only=on"})]
