#!/usr/bin/env python3
"""
Backfill missing primary_* custom metrics for historical agent execution rows.

Usage:
  TENANT=syncly uv run python scripts/backfill_primary_metrics.py --apply
"""

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.database.connection import get_database
from framework.llm.model_registry import get_model_context_window

REQUIRED_KEYS = (
    "primary_model",
    "primary_total_tokens",
    "primary_context_window_size",
    "primary_context_usage_percentage",
)


def _is_missing_required(cm: dict[str, Any] | None) -> bool:
    source = cm or {}
    return any(source.get(key) is None for key in REQUIRED_KEYS)


def _first_model(models_used: Any) -> str | None:
    if isinstance(models_used, list) and models_used:
        first = models_used[0]
        if isinstance(first, str) and first.strip():
            return first.strip()
    return None


def _build_backfilled_metrics(row: dict[str, Any]) -> dict[str, Any]:
    cm = dict(row.get("custom_metrics") or {})
    model = cm.get("primary_model") or _first_model(row.get("models_used"))
    if not model:
        raise ValueError(f"Cannot determine model for metric_id={row.get('metric_id')}")

    total_tokens = cm.get("primary_total_tokens")
    if total_tokens is None:
        total_tokens = row.get("total_tokens")
    if total_tokens is None:
        raise ValueError(f"Cannot determine total_tokens for metric_id={row.get('metric_id')}")
    total_tokens = int(total_tokens)

    context_window_size = cm.get("primary_context_window_size")
    if context_window_size is None:
        context_window_size = get_model_context_window(model)
    if context_window_size is None:
        raise ValueError(f"Context window not found for model '{model}' metric_id={row.get('metric_id')}")
    context_window_size = int(context_window_size)

    context_usage_percentage = cm.get("primary_context_usage_percentage")
    if context_usage_percentage is None:
        context_usage_percentage = (total_tokens / context_window_size) * 100.0

    cm["primary_model"] = model
    cm["primary_total_tokens"] = total_tokens
    cm["primary_context_window_size"] = context_window_size
    cm["primary_context_usage_percentage"] = float(context_usage_percentage)
    return cm


async def run(apply: bool) -> int:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT metric_id, call_id, conversation_id, models_used, total_tokens, custom_metrics
                    FROM execution_metrics
                    WHERE execution_type = 'agent'
                    ORDER BY timestamp DESC
                    """
                    )
                )
            )
            .mappings()
            .all()
        )

        to_fix: list[dict[str, Any]] = []
        errors: list[str] = []
        for row in rows:
            row_dict = dict(row)
            if not _is_missing_required(row_dict.get("custom_metrics")):
                continue
            try:
                fixed_cm = _build_backfilled_metrics(row_dict)
                to_fix.append(
                    {
                        "metric_id": row_dict["metric_id"],
                        "call_id": row_dict["call_id"],
                        "conversation_id": row_dict["conversation_id"],
                        "custom_metrics": fixed_cm,
                    }
                )
            except (KeyError, ValueError, TypeError) as exc:
                errors.append(str(exc))

        print(f"agent_metric_rows_total={len(rows)}")
        print(f"agent_metric_rows_needing_backfill={len(to_fix)}")
        print(f"agent_metric_rows_with_backfill_errors={len(errors)}")
        if errors:
            for err in errors[:10]:
                print(f"error: {err}")

        if not apply:
            print("dry_run=true (pass --apply to persist updates)")
            return 0 if not errors else 1

        if errors:
            print("Aborting apply due to unresolved rows.")
            return 1

        for row in to_fix:
            await session.execute(
                text(
                    """
                    UPDATE execution_metrics
                    SET custom_metrics = CAST(:custom_metrics AS JSON)
                    WHERE metric_id = :metric_id
                    """
                ),
                {
                    "metric_id": row["metric_id"],
                    "custom_metrics": json.dumps(row["custom_metrics"]),
                },
            )

        await session.commit()
        print(f"applied_updates={len(to_fix)}")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Persist backfilled values")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(apply=args.apply)))


if __name__ == "__main__":
    main()
