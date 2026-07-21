"""Unit coverage for batched skill support-file metadata loading."""

from __future__ import annotations

import uuid

import pytest

from framework.skills import list_skill_file_entries

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _FakeExecuteResult:
    def __init__(self, rows: list[tuple[str, str, int]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str, int]]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, captured: dict[str, object], rows: list[tuple[str, str, int]]) -> None:
        self._captured = captured
        self._rows = rows

    async def __aenter__(self):
        self._captured["sessions"] = int(self._captured.get("sessions", 0)) + 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        self._captured["queries"] = int(self._captured.get("queries", 0)) + 1
        self._captured["stmt"] = stmt
        self._captured["params"] = params
        return _FakeExecuteResult(self._rows)


class _FakeDB:
    def __init__(self, captured: dict[str, object], rows: list[tuple[str, str, int]]) -> None:
        self._captured = captured
        self._rows = rows

    def async_session_factory(self) -> _FakeSession:
        return _FakeSession(self._captured, self._rows)


@pytest.mark.asyncio
async def test_bulk_file_entries_groups_and_orders_one_query() -> None:
    first_id = "11111111-2222-4333-8444-555555555555"
    second_id = "66666666-7777-4888-8999-aaaaaaaaaaaa"
    captured: dict[str, object] = {}
    db = _FakeDB(
        captured,
        [
            (first_id, "references/a.md", 9),
            (first_id, "references/b.md", 12),
            (second_id, "assets/chart.svg", 23),
        ],
    )

    result = await list_skill_file_entries(db, [first_id, second_id])

    assert result == {
        first_id: [
            {"path": "references/a.md", "size": 9},
            {"path": "references/b.md", "size": 12},
        ],
        second_id: [{"path": "assets/chart.svg", "size": 23}],
    }
    assert captured["sessions"] == 1
    assert captured["queries"] == 1
    sql = str(captured["stmt"])
    assert "SELECT skill_id::text, path, octet_length(content)" in sql
    assert "skill_id = ANY(:skill_ids)" in sql
    assert "path <> 'SKILL.md'" in sql
    assert "ORDER BY skill_id, path" in sql
    params = captured["params"]
    assert isinstance(params, dict)
    assert params["skill_ids"] == [uuid.UUID(first_id), uuid.UUID(second_id)]


@pytest.mark.asyncio
async def test_bulk_file_entries_keys_empty_skills_without_extra_queries() -> None:
    first_id = "11111111-2222-4333-8444-555555555555"
    second_id = "66666666-7777-4888-8999-aaaaaaaaaaaa"
    captured: dict[str, object] = {}

    result = await list_skill_file_entries(_FakeDB(captured, []), [first_id, second_id])

    assert result == {first_id: [], second_id: []}
    assert captured["sessions"] == 1
    assert captured["queries"] == 1


@pytest.mark.asyncio
async def test_bulk_file_entries_short_circuits_empty_input() -> None:
    class _SessionFactoryMustNotRun:
        def async_session_factory(self):
            raise AssertionError("empty input must not open a database session")

    assert await list_skill_file_entries(_SessionFactoryMustNotRun(), []) == {}
