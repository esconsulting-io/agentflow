"""migrations.backfill_v1 walks a table in committed keyset batches and refuses statements that are not batched."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

import pytest

from agentflow_core.migrations import backfill_v1

_STATEMENT = (
    "WITH batch AS (SELECT id FROM conversation_parts WHERE id > :after AND kind IS NULL ORDER BY id "
    "LIMIT :batch_size) UPDATE conversation_parts p SET kind = :kind FROM batch WHERE p.id = batch.id RETURNING p.id"
)


class _Result:
    def __init__(self, keys: list[Any]) -> None:
        self._keys = keys

    def scalars(self) -> list[Any]:
        return self._keys


@dataclass
class _Table:
    """An in-memory table of ids; each execute rewrites the next ``batch_size`` unrewritten ids after ``after``."""

    pending: list[int]
    calls: list[dict[str, Any]] = field(default_factory=list)
    in_autocommit: bool = False
    fail_on_call: int | None = None

    def execute(self, _statement: Any, params: dict[str, Any]) -> _Result:
        assert self.in_autocommit, "batches must run inside the autocommit block"
        self.calls.append(params)
        if self.fail_on_call == len(self.calls):
            raise RuntimeError("statement timeout")
        batch = sorted(key for key in self.pending if key > params["after"])[: params["batch_size"]]
        self.pending = [key for key in self.pending if key not in batch]
        return _Result(list(reversed(batch)))  # RETURNING order is not guaranteed


@dataclass
class _Context:
    table: _Table
    as_sql: bool = False

    @contextmanager
    def autocommit_block(self) -> Iterator[None]:
        self.table.in_autocommit = True
        try:
            yield
        finally:
            self.table.in_autocommit = False


class _Op:
    def __init__(self, context: _Context) -> None:
        self._context = context

    def get_context(self) -> _Context:
        return self._context

    def get_bind(self) -> _Table:
        return self._context.table


def _install(monkeypatch: pytest.MonkeyPatch, table: _Table, *, as_sql: bool = False) -> None:
    monkeypatch.setattr(backfill_v1, "op", _Op(_Context(table, as_sql=as_sql)))


def test_batches_walk_the_keys_in_order_until_a_short_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _Table(pending=list(range(1, 8)))
    _install(monkeypatch, table)

    total = backfill_v1.run_batched("fill_kind", _STATEMENT, start_after=0, params={"kind": "message"}, batch_size=3)

    assert total == 7
    assert table.pending == []
    assert [call["after"] for call in table.calls] == [0, 3, 6]
    assert all(call["kind"] == "message" and call["batch_size"] == 3 for call in table.calls)


def test_an_exact_multiple_ends_on_an_empty_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _Table(pending=[1, 2, 3, 4])
    _install(monkeypatch, table)

    assert backfill_v1.run_batched("fill_kind", _STATEMENT, start_after=0, batch_size=2) == 4
    assert [call["after"] for call in table.calls] == [0, 2, 4]


def test_a_rerun_after_a_failed_batch_resumes_without_redoing_committed_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _Table(pending=list(range(1, 10)), fail_on_call=2)
    _install(monkeypatch, table)
    with pytest.raises(RuntimeError, match="statement timeout"):
        backfill_v1.run_batched("fill_kind", _STATEMENT, start_after=0, batch_size=3)
    assert table.pending == list(range(4, 10))  # the first batch stayed committed

    table.fail_on_call = None
    table.calls.clear()
    assert backfill_v1.run_batched("fill_kind", _STATEMENT, start_after=0, batch_size=3) == 6
    assert table.pending == []


def test_max_batches_stops_early_and_leaves_the_rest_for_the_next_run(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _Table(pending=list(range(1, 10)))
    _install(monkeypatch, table)

    assert backfill_v1.run_batched("fill_kind", _STATEMENT, start_after=0, batch_size=2, max_batches=2) == 4
    assert table.pending == list(range(5, 10))


def test_offline_sql_mode_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Table(pending=[1]), as_sql=True)
    with pytest.raises(RuntimeError, match="offline"):
        backfill_v1.run_batched("fill_kind", _STATEMENT, start_after=0)


@pytest.mark.parametrize(
    ("statement", "kwargs"),
    [
        ("UPDATE conversation_parts SET kind = 'message' RETURNING id", {}),
        (_STATEMENT.replace("LIMIT :batch_size", "LIMIT 1000"), {}),
        (_STATEMENT.replace(" RETURNING p.id", ""), {}),
        (_STATEMENT.replace("id > :after", "id > 0"), {}),
        (_STATEMENT, {"batch_size": 0}),
        (_STATEMENT, {"batch_size": backfill_v1.MAX_BATCH_SIZE + 1}),
        (_STATEMENT, {"max_batches": 0}),
        (_STATEMENT, {"params": {"after": 5}}),
    ],
)
def test_unbatched_or_unsafe_input_is_rejected_before_touching_the_database(
    monkeypatch: pytest.MonkeyPatch, statement: str, kwargs: dict[str, Any]
) -> None:
    table = _Table(pending=[1])
    _install(monkeypatch, table)
    with pytest.raises(ValueError):
        backfill_v1.run_batched("fill_kind", statement, start_after=0, **kwargs)
    assert table.calls == []


def test_the_name_must_be_an_identifier() -> None:
    with pytest.raises(ValueError, match="identifier"):
        backfill_v1.run_batched("Fill Kind", _STATEMENT, start_after=0)
