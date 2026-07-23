"""Pin removal of redundant conversation marker severity."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def test_migration_drops_conversation_marker_severity() -> None:
    module = importlib.reload(importlib.import_module("migrations.versions.0157_drop_conversation_marker_severity"))
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    class _FakeOp:
        def drop_constraint(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("drop_constraint", args, kwargs))

        def drop_column(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("drop_column", args, kwargs))

    module.op = _FakeOp()  # type: ignore[attr-defined]
    try:
        module.upgrade()
    finally:
        module.op = importlib.import_module("alembic").op  # type: ignore[attr-defined]

    assert module.revision == "0157_drop_conversation_marker_severity"
    assert module.down_revision == "0156_default_approvals_never_expire"
    assert calls == [
        (
            "drop_constraint",
            ("check_conversation_marker_severity", "conversation_markers"),
            {"type_": "check"},
        ),
        ("drop_column", ("conversation_markers", "severity"), {}),
    ]
