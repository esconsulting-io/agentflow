"""Focused contracts for memory embedding provenance backfill."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from framework.context.tool_context import get_auth_principal, get_tenant_id
from framework.memory.embedding import MEMORY_EMBEDDING_MODEL
from scripts import backfill_memory_embeddings

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


class _Result:
    def __init__(self, rows: list[dict[str, str]], *, scalar: int | None = None) -> None:
        self._rows = rows
        self._scalar = scalar

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[dict[str, str]]:
        return self._rows

    def scalar_one(self) -> int:
        assert self._scalar is not None
        return self._scalar

    def scalars(self) -> _Result:
        return self


class _Session:
    def __init__(self, *, pending_count: int = 0, updated_rows: bool = True) -> None:
        self.select_count = 0
        self.pending_count = pending_count
        self.updated_rows = updated_rows
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.commit = AsyncMock()

    async def execute(self, statement: Any, params: dict[str, Any]) -> _Result:
        sql = " ".join(str(statement).split())
        self.calls.append((sql, params))
        if sql.startswith("SELECT count(*)"):
            return _Result([], scalar=self.pending_count)
        if sql.startswith("SELECT"):
            self.select_count += 1
            return (
                _Result(
                    [
                        {
                            "id": "00000000-0000-4000-8000-000000000001",
                            "content": "fact",
                        }
                    ]
                )
                if self.select_count == 1
                else _Result([])
            )
        if sql.startswith("WITH payload"):
            return _Result([{"id": "00000000-0000-4000-8000-000000000001"}] if self.updated_rows else [])
        return _Result([])


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        return None


async def test_backfill_reembeds_mismatched_models_and_writes_vector_with_model_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "bedrock/amazon.titan-embed-text-v2:0"
    resolve = AsyncMock(return_value=model)
    monkeypatch.setattr(backfill_memory_embeddings, "resolve_memory_embedding_model", resolve)
    session = _Session()
    db = SimpleNamespace(async_session_factory=lambda: _SessionContext(session))
    monkeypatch.setattr(backfill_memory_embeddings, "get_database", AsyncMock(return_value=db))
    embed = AsyncMock(return_value=[[1.0, 0.0]])
    monkeypatch.setattr(backfill_memory_embeddings, "embed_memory_contents", embed)

    assert await backfill_memory_embeddings.run(apply=True) == 0

    select_sql, select_params = session.calls[0]
    assert "content_embedding IS NULL OR content_embedding_model IS DISTINCT FROM :embedding_model" in select_sql
    assert select_params["embedding_model"] == model
    assert select_params["owner_user_id"] is None
    assert select_params["last_id"] is None
    assert "id > CAST(:last_id AS uuid)" in select_sql
    assert "ORDER BY id" in select_sql

    update_sql, update_params = session.calls[1]
    assert "SET content_embedding = CAST(payload.embedding AS vector)" in update_sql
    assert "content_embedding_model = payload.embedding_model" in update_sql
    assert "memory.content = payload.content" in update_sql
    assert "memory.owner_user_id = :owner_user_id" in update_sql
    assert "memory.kind = 'archival'" in update_sql
    assert "memory.deleted_at IS NULL" in update_sql
    assert "RETURNING memory.id" in update_sql
    assert json.loads(update_params["payload"]) == [
        {
            "memory_id": "00000000-0000-4000-8000-000000000001",
            "content": "fact",
            "embedding": "[1.0,0.0]",
            "embedding_model": model,
        }
    ]
    embed.assert_awaited_once_with(["fact"], model=model)
    session.commit.assert_awaited_once()
    resolve.assert_awaited_once_with()


async def test_backfill_dry_run_counts_all_pending_rows_without_embedding_or_writing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = _Session(pending_count=73)
    db = SimpleNamespace(async_session_factory=lambda: _SessionContext(session))
    monkeypatch.setattr(backfill_memory_embeddings, "get_database", AsyncMock(return_value=db))
    embed = AsyncMock()
    monkeypatch.setattr(backfill_memory_embeddings, "embed_memory_contents", embed)

    assert await backfill_memory_embeddings.run(apply=False) == 1

    assert len(session.calls) == 1
    count_sql, count_params = session.calls[0]
    assert "SELECT count(*)" in count_sql
    assert "content_embedding IS NULL OR content_embedding_model IS DISTINCT FROM :embedding_model" in count_sql
    assert count_params == {"embedding_model": MEMORY_EMBEDDING_MODEL, "owner_user_id": None}
    embed.assert_not_awaited()
    session.commit.assert_not_awaited()
    assert capsys.readouterr().out.splitlines() == [
        "archival_rows_requiring_embedding=73",
        "dry_run=true (pass --apply to persist embeddings)",
    ]


async def test_backfill_apply_fails_when_pending_rows_cannot_stabilize(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    session = _Session(pending_count=1, updated_rows=False)
    db = SimpleNamespace(async_session_factory=lambda: _SessionContext(session))
    monkeypatch.setattr(backfill_memory_embeddings, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        backfill_memory_embeddings,
        "embed_memory_contents",
        AsyncMock(return_value=[[1.0, 0.0]]),
    )

    assert await backfill_memory_embeddings.run(apply=True) == 1
    assert "backfill_incomplete=true" in capsys.readouterr().out


async def test_apply_runs_with_owned_budget_runtime_and_service_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    async def _start() -> None:
        events.append("start")

    async def _close() -> None:
        events.append("close")

    async def _run(
        *,
        apply: bool,
        owner_user_id: str | None,
        batch_size: int,
        pause_seconds: float,
    ) -> int:
        principal = get_auth_principal()
        assert apply is True
        assert owner_user_id == "owner-1"
        assert batch_size == 8
        assert pause_seconds == 1.5
        assert get_tenant_id() == "tenant-a"
        assert principal is not None
        assert principal.tenant_name == "tenant-a"
        assert principal.runtime_budget_context is not None
        events.append("run")
        return 0

    monkeypatch.setattr(backfill_memory_embeddings, "start_funder_runtime", _start)
    monkeypatch.setattr(backfill_memory_embeddings, "close_funder_runtime", _close)
    monkeypatch.setattr(backfill_memory_embeddings, "run", _run)

    assert (
        await backfill_memory_embeddings.run_for_tenant(
            "tenant-a",
            apply=True,
            owner_user_id="owner-1",
            batch_size=8,
            pause_seconds=1.5,
        )
        == 0
    )
    assert events == ["start", "run", "close"]
    assert get_auth_principal() is None


async def test_apply_closes_budget_runtime_when_backfill_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    close = AsyncMock()
    monkeypatch.setattr(backfill_memory_embeddings, "start_funder_runtime", AsyncMock())
    monkeypatch.setattr(backfill_memory_embeddings, "close_funder_runtime", close)
    monkeypatch.setattr(
        backfill_memory_embeddings,
        "run",
        AsyncMock(side_effect=RuntimeError("provider failed")),
    )

    with pytest.raises(RuntimeError, match="provider failed"):
        await backfill_memory_embeddings.run_for_tenant("tenant-a", apply=True)

    close.assert_awaited_once()


async def test_dry_run_does_not_require_budget_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    start = AsyncMock()
    close = AsyncMock()
    run = AsyncMock(return_value=0)
    monkeypatch.setattr(backfill_memory_embeddings, "start_funder_runtime", start)
    monkeypatch.setattr(backfill_memory_embeddings, "close_funder_runtime", close)
    monkeypatch.setattr(backfill_memory_embeddings, "run", run)

    assert await backfill_memory_embeddings.run_for_tenant("tenant-a", apply=False) == 0

    start.assert_not_awaited()
    close.assert_not_awaited()
    run.assert_awaited_once_with(
        apply=False,
        owner_user_id=None,
        batch_size=backfill_memory_embeddings._DEFAULT_BATCH_SIZE,
        pause_seconds=0.0,
    )


async def test_apply_uses_configured_batch_size_and_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session()
    db = SimpleNamespace(async_session_factory=lambda: _SessionContext(session))
    monkeypatch.setattr(backfill_memory_embeddings, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        backfill_memory_embeddings,
        "embed_memory_contents",
        AsyncMock(return_value=[[1.0, 0.0]]),
    )
    pause = AsyncMock()
    monkeypatch.setattr(backfill_memory_embeddings.asyncio, "sleep", pause)

    assert await backfill_memory_embeddings.run(apply=True, batch_size=7, pause_seconds=0.5) == 0

    select_params = session.calls[0][1]
    assert select_params["limit"] == 7
    pause.assert_awaited_once_with(0.5)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"batch_size": 0}, "batch_size must be between"),
        ({"batch_size": 33}, "batch_size must be between"),
        ({"pause_seconds": -0.1}, "pause_seconds must be finite and non-negative"),
        ({"pause_seconds": float("nan")}, "pause_seconds must be finite and non-negative"),
        ({"pause_seconds": float("inf")}, "pause_seconds must be finite and non-negative"),
        ({"pause_seconds": float("-inf")}, "pause_seconds must be finite and non-negative"),
    ],
)
async def test_run_rejects_unsafe_throttle_values(kwargs: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        await backfill_memory_embeddings.run(apply=True, **kwargs)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-0.1"])
async def test_cli_rejects_unsafe_pause_values(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="pause seconds must be finite and non-negative"):
        backfill_memory_embeddings._pause_seconds(value)


async def test_cli_failure_exits_distinctly_from_pending_work(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused")
    monkeypatch.setenv("TENANT", "tenant-a")
    monkeypatch.setattr(backfill_memory_embeddings.sys, "argv", ["backfill_memory_embeddings.py", "--apply"])
    # A plain Mock raises before asyncio.run, which cannot start inside this
    # test's running loop; the CLI's failure handling is the same either way.
    monkeypatch.setattr(
        backfill_memory_embeddings,
        "run_for_tenant",
        Mock(side_effect=RuntimeError("provider failed")),
    )

    with pytest.raises(SystemExit) as exit_info:
        backfill_memory_embeddings.main()

    assert exit_info.value.code == backfill_memory_embeddings._EXIT_FAILED != 1
    captured = capsys.readouterr()
    assert "backfill_failed=true" in captured.out
    assert "RuntimeError: provider failed" in captured.err


@pytest.mark.parametrize("missing", ["DATABASE_URL", "TENANT"])
async def test_cli_missing_configuration_is_a_failure_not_pending_work(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused")
    monkeypatch.setenv("TENANT", "tenant-a")
    monkeypatch.delenv(missing)
    monkeypatch.setattr(backfill_memory_embeddings.sys, "argv", ["backfill_memory_embeddings.py"])

    with pytest.raises(SystemExit) as exit_info:
        backfill_memory_embeddings.main()

    assert exit_info.value.code == backfill_memory_embeddings._EXIT_FAILED
