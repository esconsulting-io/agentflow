from __future__ import annotations

from typing import Any

import pytest

from framework.services import outbox_service


class _FakeMappingResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _FakeMappingResult:
        return self

    def first(self) -> dict[str, Any] | None:
        return self._row


class _FakeSession:
    def __init__(self, db: _FakeDB) -> None:
        self.db = db
        self.committed = False
        self.rolled_back = False
        self.open_transaction = False
        self.statements: list[str] = []

    def in_transaction(self) -> bool:
        return self.open_transaction

    async def __aenter__(self) -> _FakeSession:
        self.db.active_sessions += 1
        self.db.sessions.append(self)
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.db.active_sessions -= 1

    async def execute(self, stmt: object, params: dict[str, Any] | None = None) -> _FakeMappingResult:
        sql = str(stmt)
        self.statements.append(sql)
        self.open_transaction = True
        if sql.startswith("SELECT id, handler, payload, attempts") and "FROM persistence_outbox" in sql:
            return _FakeMappingResult(
                {
                    "id": "row_1",
                    "handler": "lease_test",
                    "payload": {"ok": True},
                    "attempts": 0,
                    "operator_retried_at": None,
                }
            )
        return _FakeMappingResult(None)

    async def commit(self) -> None:
        if self.db.fail_release_commit and any("DELETE FROM persistence_outbox" in stmt for stmt in self.statements):
            raise RuntimeError("release failed")
        self.committed = True
        self.open_transaction = False

    async def rollback(self) -> None:
        self.rolled_back = True
        self.open_transaction = False


class _FakeDB:
    def __init__(self) -> None:
        self.active_sessions = 0
        self.sessions: list[_FakeSession] = []
        self.fail_release_commit = False

    def async_session_factory(self) -> _FakeSession:
        return _FakeSession(self)


async def test_inline_outbox_handler_runs_inside_claim_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    handler_observations: list[tuple[int, bool]] = []

    async def _get_database() -> _FakeDB:
        return db

    async def _handler(_payload: dict[str, Any]) -> None:
        handler_observations.append((db.active_sessions, db.sessions[0].committed))

    monkeypatch.setattr(outbox_service, "get_database", _get_database)
    monkeypatch.setitem(outbox_service._handlers, "lease_test", _handler)

    await outbox_service._apply_with_claim("row_1", "lease_test", {"ok": True})

    assert handler_observations == [(1, False)]
    assert len(db.sessions) == 1
    assert not any("next_retry_at = NOW() + make_interval" in stmt for stmt in db.sessions[0].statements)
    assert any("DELETE FROM persistence_outbox" in stmt for stmt in db.sessions[0].statements)


async def test_inline_outbox_schedules_post_commit_action_only_after_durable_job_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDB()
    scheduled_after_commit: list[bool] = []

    async def _get_database() -> _FakeDB:
        return db

    async def _action() -> None:
        pass

    async def _handler(_payload: dict[str, Any]) -> outbox_service.OutboxPostCommit:
        return outbox_service.OutboxPostCommit(callback=_action, description="wake-now")

    def _fire_and_forget(coro, *, description: str, on_error=None):  # noqa: ANN001, ARG001
        scheduled_after_commit.append(db.sessions[0].committed)
        assert description == "wake-now"
        coro.close()

    monkeypatch.setattr(outbox_service, "get_database", _get_database)
    monkeypatch.setattr(outbox_service, "fire_and_forget", _fire_and_forget)
    monkeypatch.setitem(outbox_service._handlers, "lease_test", _handler)

    await outbox_service._apply_with_claim("row_1", "lease_test", {"ok": True})

    assert scheduled_after_commit == [True]


async def test_inline_outbox_logs_release_failure_after_handler_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDB()
    db.fail_release_commit = True
    handler_calls = 0
    warnings: list[dict[str, Any]] = []

    async def _get_database() -> _FakeDB:
        return db

    async def _handler(_payload: dict[str, Any]) -> None:
        nonlocal handler_calls
        handler_calls += 1

    def _warning(message: str, **kwargs: Any) -> None:
        warnings.append({"message": message, **kwargs})

    monkeypatch.setattr(outbox_service, "get_database", _get_database)
    monkeypatch.setattr(outbox_service.logger, "warning", _warning)
    monkeypatch.setitem(outbox_service._handlers, "lease_test", _handler)

    await outbox_service._apply_with_claim("row_1", "lease_test", {"ok": True})

    assert handler_calls == 1
    assert len(warnings) == 1
    assert warnings[0]["event"] == "outbox.inline_apply.release_failed"
    assert db.sessions[0].rolled_back
    assert not db.sessions[0].committed
    assert warnings[0]["data"] == {"handler_name": "lease_test", "row_id": "row_1", "error_type": "RuntimeError"}


async def test_inline_outbox_logs_handler_failure_with_row_context(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    warnings: list[dict[str, Any]] = []

    async def _get_database() -> _FakeDB:
        return db

    async def _handler(_payload: dict[str, Any]) -> None:
        raise RuntimeError("handler boom: synthetic-secret-marker-outbox")

    def _warning(message: str, **kwargs: Any) -> None:
        warnings.append({"message": message, **kwargs})

    monkeypatch.setattr(outbox_service, "get_database", _get_database)
    monkeypatch.setattr(outbox_service.logger, "warning", _warning)
    monkeypatch.setitem(outbox_service._handlers, "lease_test", _handler)

    await outbox_service._apply_with_claim("row_1", "lease_test", {"ok": True})

    assert len(warnings) == 1
    assert warnings[0]["event"] == "outbox.inline_apply.handler_failed"
    assert "synthetic-secret-marker-outbox" not in str(warnings)
    assert warnings[0]["data"] == {"handler_name": "lease_test", "row_id": "row_1", "error_type": "RuntimeError"}


async def test_enqueue_and_apply_awaits_the_application(monkeypatch: pytest.MonkeyPatch) -> None:
    """``enqueue_outbox_and_apply`` must enqueue durably (no inline
    fire-and-forget) and then AWAIT the apply, so the row is present for the
    caller's next read (the streaming begin relies on this ordering)."""
    order: list[str] = []

    async def _fake_enqueue(handler_name: str, payload: dict[str, Any], *, apply_inline: bool = True) -> str:
        # The durable INSERT must not also kick off a fire-and-forget apply —
        # the helper awaits the apply explicitly.
        assert apply_inline is False
        order.append("enqueue")
        return "row_1"

    db = _FakeDB()

    async def _get_database() -> _FakeDB:
        return db

    async def _handler(_payload: dict[str, Any]) -> None:
        order.append("apply")

    monkeypatch.setattr(outbox_service, "enqueue_outbox", _fake_enqueue)
    monkeypatch.setattr(outbox_service, "get_database", _get_database)
    monkeypatch.setitem(outbox_service._handlers, "lease_test", _handler)

    result = await outbox_service.enqueue_outbox_and_apply("lease_test", {"ok": True})

    assert result == "row_1"
    assert order == ["enqueue", "apply"]
    # Applied under its claim and released before the caller reads.
    assert any("DELETE FROM persistence_outbox" in stmt for stmt in db.sessions[0].statements)
