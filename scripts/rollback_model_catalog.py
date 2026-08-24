#!/usr/bin/env python3
"""Atomically roll the global model catalog back to an explicit snapshot."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import json
import logging
import os
import sys
from typing import Any, Sequence

import sqlalchemy as sa


class RollbackCommandError(RuntimeError):
    """An operator-safe rollback validation failure."""


class RollbackCasLoss(RollbackCommandError):
    """The catalog head changed after the operator inspected it."""


@dataclass(frozen=True)
class RollbackPlan:
    current_snapshot_id: str
    target_snapshot_id: str
    expected_revision: int


def _positive_revision(value: str) -> int:
    revision = int(value)
    if revision < 1:
        raise argparse.ArgumentTypeError("expected head revision must be at least 1")
    return revision


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-snapshot-id", required=True, help="Exact prior snapshot to restore")
    parser.add_argument(
        "--expected-head-revision",
        required=True,
        type=_positive_revision,
        help="Current head revision observed before running this command",
    )
    return parser


def _sync_database_url() -> str:
    raw_url = os.getenv("AGENTFLOW_CONTROL_DATABASE_URL", "").strip()
    if not raw_url:
        raise RollbackCommandError("AGENTFLOW_CONTROL_DATABASE_URL is required")
    try:
        parsed = sa.engine.make_url(raw_url)
    except (TypeError, ValueError, sa.exc.ArgumentError) as exc:
        raise RollbackCommandError("AGENTFLOW_CONTROL_DATABASE_URL is invalid") from exc
    if parsed.drivername in {"postgresql", "postgres", "postgresql+asyncpg", "postgresql+psycopg2"}:
        parsed = parsed.set(drivername="postgresql+psycopg")
    if parsed.drivername != "postgresql+psycopg":
        raise RollbackCommandError("AGENTFLOW_CONTROL_DATABASE_URL must use PostgreSQL")
    return parsed.render_as_string(hide_password=False)


async def rollback_model_catalog_head(*, expected_revision: int) -> Any:
    from framework.llm.model_catalog_store import rollback_model_catalog_head as rollback

    return await rollback(expected_revision=expected_revision)


async def close_model_catalog_store() -> None:
    from framework.llm.model_catalog_store import close_model_catalog_store as close

    await close()


def _inspect_rollback_plan(*, target_snapshot_id: str, expected_revision: int) -> RollbackPlan:
    if not target_snapshot_id or target_snapshot_id.strip() != target_snapshot_id:
        raise RollbackCommandError("target snapshot id must be a non-empty exact value")
    engine: sa.Engine | None = None
    try:
        engine = sa.create_engine(_sync_database_url(), poolclass=sa.pool.NullPool)
        with engine.connect() as connection:
            head = (
                connection.execute(
                    sa.text(
                        """
                    SELECT snapshot_id, revision
                    FROM model_catalog_head
                    WHERE singleton_id = 1 AND snapshot_id IS NOT NULL
                    """
                    )
                )
                .mappings()
                .one_or_none()
            )
            if head is None:
                raise RollbackCommandError("model catalog head is empty")
            current_revision = int(head["revision"])
            current_snapshot_id = str(head["snapshot_id"])
            if current_revision != expected_revision:
                raise RollbackCasLoss("model catalog head revision changed; inspect the current head and retry")
            rollback_target = connection.scalar(
                sa.text(
                    """
                    SELECT snapshot_id
                    FROM model_catalog_head_history
                    WHERE revision < :expected_revision
                      AND snapshot_id <> :current_snapshot_id
                    ORDER BY revision DESC
                    LIMIT 1
                    """
                ),
                {
                    "expected_revision": expected_revision,
                    "current_snapshot_id": current_snapshot_id,
                },
            )
    except RollbackCommandError:
        raise
    except (ImportError, OSError, sa.exc.SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise RollbackCommandError("model catalog rollback preflight could not read the configured store") from exc
    finally:
        if engine is not None:
            engine.dispose()

    if not isinstance(rollback_target, str):
        raise RollbackCommandError("model catalog has no prior distinct snapshot to restore")
    if rollback_target != target_snapshot_id:
        raise RollbackCommandError("target snapshot is not the current durable rollback candidate")
    return RollbackPlan(current_snapshot_id, rollback_target, expected_revision)


def _result_snapshot_id(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    snapshot_id = snapshot.get("snapshot_id")
    return snapshot_id if isinstance(snapshot_id, str) else None


async def _run(args: argparse.Namespace) -> int:
    try:
        plan = await asyncio.to_thread(
            _inspect_rollback_plan,
            target_snapshot_id=args.target_snapshot_id,
            expected_revision=args.expected_head_revision,
        )
        result = await rollback_model_catalog_head(expected_revision=plan.expected_revision)
        if result is None:
            raise RollbackCommandError("model catalog rollback was not committed")
        if not result.committed:
            raise RollbackCasLoss("model catalog head revision changed; inspect the current head and retry")
        if _result_snapshot_id(result.state.payload) != plan.target_snapshot_id:
            raise RollbackCommandError("model catalog rollback returned an unexpected target snapshot")
        print(
            json.dumps(
                {
                    "status": "rolled_back",
                    "previous_snapshot_id": plan.current_snapshot_id,
                    "snapshot_id": plan.target_snapshot_id,
                    "revision": result.state.revision,
                },
                sort_keys=True,
            )
        )
        return 0
    except RollbackCasLoss as exc:
        print(json.dumps({"status": "cas_lost", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 3
    except RollbackCommandError as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - never expose connection details in operator output
        print(
            json.dumps({"status": "failed", "error": "model catalog rollback failed"}, sort_keys=True),
            file=sys.stderr,
        )
        return 1
    finally:
        await close_model_catalog_store()


def main(argv: Sequence[str] | None = None) -> int:
    # Keep the CLI's single-JSON output unpolluted by application bootstrap
    # logs, then restore logging for callers that invoke main() in-process.
    application_logger = logging.getLogger("agent_framework")
    previously_disabled = application_logger.disabled
    application_logger.disabled = True
    try:
        return asyncio.run(_run(_parser().parse_args(argv)))
    finally:
        application_logger.disabled = previously_disabled


if __name__ == "__main__":
    raise SystemExit(main())
