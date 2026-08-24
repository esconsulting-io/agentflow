from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock

from framework.llm.model_catalog_store import CatalogCommitResult, CatalogStoreState
from scripts import rollback_model_catalog as command


def _args(*, target: str = "catalog:first", revision: int = 2) -> argparse.Namespace:
    return argparse.Namespace(target_snapshot_id=target, expected_head_revision=revision)


def _state(*, snapshot_id: str, revision: int) -> CatalogStoreState:
    return CatalogStoreState(
        payload={"snapshot": {"snapshot_id": snapshot_id}},
        revision=revision,
        committed_at=datetime.now(timezone.utc),
    )


def test_operator_rollback_commits_the_explicit_preflighted_target(monkeypatch, capsys) -> None:
    plan = command.RollbackPlan("catalog:second", "catalog:first", 2)
    rollback = AsyncMock(return_value=CatalogCommitResult(True, _state(snapshot_id="catalog:first", revision=3)))
    close = AsyncMock()
    monkeypatch.setattr(command, "_inspect_rollback_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(command, "rollback_model_catalog_head", rollback)
    monkeypatch.setattr(command, "close_model_catalog_store", close)

    assert asyncio.run(command._run(_args())) == 0

    assert json.loads(capsys.readouterr().out) == {
        "previous_snapshot_id": "catalog:second",
        "revision": 3,
        "snapshot_id": "catalog:first",
        "status": "rolled_back",
    }
    rollback.assert_awaited_once_with(expected_revision=2)
    close.assert_awaited_once_with()


def test_operator_rollback_rejects_invalid_target_before_mutation(monkeypatch, capsys) -> None:
    def reject(**_kwargs) -> command.RollbackPlan:
        raise command.RollbackCommandError("target snapshot is not the current durable rollback candidate")

    rollback = AsyncMock()
    monkeypatch.setattr(command, "_inspect_rollback_plan", reject)
    monkeypatch.setattr(command, "rollback_model_catalog_head", rollback)
    monkeypatch.setattr(command, "close_model_catalog_store", AsyncMock())

    assert asyncio.run(command._run(_args(target="catalog:not-a-candidate"))) == 2

    assert json.loads(capsys.readouterr().err)["status"] == "rejected"
    rollback.assert_not_awaited()


def test_operator_rollback_returns_nonzero_when_cas_is_lost(monkeypatch, capsys) -> None:
    plan = command.RollbackPlan("catalog:second", "catalog:first", 2)
    rollback = AsyncMock(return_value=CatalogCommitResult(False, _state(snapshot_id="catalog:third", revision=3)))
    monkeypatch.setattr(command, "_inspect_rollback_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(command, "rollback_model_catalog_head", rollback)
    monkeypatch.setattr(command, "close_model_catalog_store", AsyncMock())

    assert asyncio.run(command._run(_args())) == 3

    assert json.loads(capsys.readouterr().err)["status"] == "cas_lost"


def test_operator_rollback_never_prints_unexpected_connection_details(monkeypatch, capsys) -> None:
    secret = "postgresql://operator:super-secret@database/catalog"

    def fail(**_kwargs) -> command.RollbackPlan:
        raise RuntimeError(secret)

    monkeypatch.setattr(command, "_inspect_rollback_plan", fail)
    monkeypatch.setattr(command, "close_model_catalog_store", AsyncMock())

    assert asyncio.run(command._run(_args())) == 1

    captured = capsys.readouterr()
    assert secret not in captured.err
    assert json.loads(captured.err) == {"error": "model catalog rollback failed", "status": "failed"}
