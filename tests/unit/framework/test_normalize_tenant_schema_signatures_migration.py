from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


class _ScalarValues:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def all(self) -> list[Any]:
        return self._values


class _MappingValues:
    def __init__(self, values: list[dict[str, Any]]) -> None:
        self._values = values

    def all(self) -> list[dict[str, Any]]:
        return self._values


class _Result:
    def __init__(
        self,
        *,
        scalar_values: list[Any] | None = None,
        mapping_values: list[dict[str, Any]] | None = None,
        scalar: Any = None,
    ) -> None:
        self._scalar_values = scalar_values or []
        self._mapping_values = mapping_values or []
        self._scalar = scalar

    def scalars(self) -> _ScalarValues:
        return _ScalarValues(self._scalar_values)

    def mappings(self) -> _MappingValues:
        return _MappingValues(self._mapping_values)

    def scalar_one(self) -> Any:
        return self._scalar


class _Bind:
    def __init__(self, results: list[_Result]) -> None:
        self._results = list(results)
        self.statements: list[str] = []

    def execute(self, statement: Any) -> _Result:
        self.statements.append(str(statement))
        return self._results.pop(0)


class _FakeOp:
    def __init__(self, bind: _Bind) -> None:
        self._bind = bind
        self.dropped_columns: list[tuple[str, str]] = []

    def get_bind(self) -> _Bind:
        return self._bind

    def drop_column(self, table_name: str, column_name: str) -> None:
        self.dropped_columns.append((table_name, column_name))


def _load_migration_module():
    return importlib.reload(importlib.import_module("migrations.versions.0147_normalize_tenant_schema_signatures"))


def _column(table_name: str, column_name: str, data_type: str) -> dict[str, str]:
    return {"table_name": table_name, "column_name": column_name, "data_type": data_type}


def _run_upgrade(monkeypatch: pytest.MonkeyPatch, results: list[_Result]):
    module = _load_migration_module()
    fake_op = _FakeOp(_Bind(results))
    monkeypatch.setattr(module, "op", fake_op)
    module.upgrade()
    return module, fake_op


def test_revision_merges_index_usage_hardening_and_agent_prompt_chips() -> None:
    module = _load_migration_module()

    assert module.revision == "0147_normalize_tenant_schema_signatures"
    assert module.down_revision == ("0146_index_usage_hardening", "0146_agent_prompt_chips")


def test_upgrade_accepts_signature_with_neither_column(monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake_op = _run_upgrade(
        monkeypatch,
        [_Result(scalar_values=[]), _Result(mapping_values=[])],
    )

    assert fake_op.dropped_columns == []


def test_upgrade_accepts_expires_at_only_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake_op = _run_upgrade(
        monkeypatch,
        [
            _Result(scalar_values=[]),
            _Result(
                mapping_values=[
                    _column("conversation_markers", "expires_at", "timestamp without time zone"),
                ]
            ),
            _Result(scalar=0),
        ],
    )

    assert fake_op.dropped_columns == [("conversation_markers", "expires_at")]


def test_upgrade_accepts_both_column_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake_op = _run_upgrade(
        monkeypatch,
        [
            _Result(scalar_values=[]),
            _Result(
                mapping_values=[
                    _column("agents", "preserve_recent_turns", "integer"),
                    _column("conversation_markers", "expires_at", "timestamp with time zone"),
                ]
            ),
            _Result(scalar=0),
            _Result(scalar=0),
        ],
    )

    assert fake_op.dropped_columns == [
        ("agents", "preserve_recent_turns"),
        ("conversation_markers", "expires_at"),
    ]


def test_upgrade_rejects_unrecognized_preserve_only_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(
        _Bind(
            [
                _Result(scalar_values=[]),
                _Result(mapping_values=[_column("agents", "preserve_recent_turns", "integer")]),
            ]
        )
    )
    monkeypatch.setattr(module, "op", fake_op)

    with pytest.raises(RuntimeError, match="unrecognized tenant schema signature"):
        module.upgrade()

    assert fake_op.dropped_columns == []


def test_upgrade_rejects_missing_required_table(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(_Bind([_Result(scalar_values=["conversation_markers"])]))
    monkeypatch.setattr(module, "op", fake_op)

    with pytest.raises(RuntimeError, match="required base table.*conversation_markers"):
        module.upgrade()

    assert fake_op.dropped_columns == []


def test_upgrade_rejects_unexpected_column_type(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(
        _Bind(
            [
                _Result(scalar_values=[]),
                _Result(mapping_values=[_column("conversation_markers", "expires_at", "date")]),
            ]
        )
    )
    monkeypatch.setattr(module, "op", fake_op)

    with pytest.raises(RuntimeError, match="expected type.*found date"):
        module.upgrade()

    assert fake_op.dropped_columns == []


def test_upgrade_rejects_unexpected_preserve_recent_turns_values(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(
        _Bind(
            [
                _Result(scalar_values=[]),
                _Result(
                    mapping_values=[
                        _column("agents", "preserve_recent_turns", "integer"),
                        _column("conversation_markers", "expires_at", "timestamp without time zone"),
                    ]
                ),
                _Result(scalar=1),
            ]
        )
    )
    monkeypatch.setattr(module, "op", fake_op)

    with pytest.raises(RuntimeError, match="does not contain the expected orphaned value 10"):
        module.upgrade()

    assert fake_op.dropped_columns == []


def test_upgrade_rejects_populated_expires_at(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration_module()
    fake_op = _FakeOp(
        _Bind(
            [
                _Result(scalar_values=[]),
                _Result(
                    mapping_values=[
                        _column("conversation_markers", "expires_at", "timestamp without time zone"),
                    ]
                ),
                _Result(scalar=True),
            ]
        )
    )
    monkeypatch.setattr(module, "op", fake_op)

    with pytest.raises(RuntimeError, match="at least one row.*non-null value"):
        module.upgrade()

    assert fake_op.dropped_columns == []
