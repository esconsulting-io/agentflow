"""Extract replayable evaluation datasets from real conversation_parts.

Usage:
    uv run python -m scripts.eval.extract --conversation-id <id> --output tmp/evals/test.json
    uv run python -m scripts.eval.extract --user-id <uid> --limit 10 --output tmp/evals/batch.json
"""

import argparse
import asyncio
import json
import os
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from framework.database.base import AGENT_TEXT_PART_TYPE
from scripts.eval.models import EvalDataset, EvalTurn

DEFAULT_DB_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/agentflow",
)


async def _extract_single(engine, conversation_id: str) -> EvalDataset:
    """Extract a single conversation into an EvalDataset."""
    async with engine.connect() as conn:
        conv_row = await conn.execute(
            text("""
                SELECT c.id AS conversation_id, COALESCE(a.name, 'MainAgent') as agent_name
                FROM conversations c
                LEFT JOIN agents a ON c.agent_id = a.id
                WHERE c.id = :cid
            """),
            {"cid": conversation_id},
        )
        conv = conv_row.first()
        if not conv:
            raise ValueError(f"Conversation {conversation_id} not found")

        parts_result = await conn.execute(
            text("""
                SELECT seq, part_type, content, tool_name, call_id, parent_call_id,
                       duration_ms, extra_metadata
                FROM conversation_parts
                WHERE conversation_id = :cid
                ORDER BY seq
            """),
            {"cid": conversation_id},
        )
        parts = parts_result.all()

        metrics_result = await conn.execute(
            text("""
                SELECT call_id, total_cost, total_tokens, input_tokens, output_tokens,
                       duration_ms, models_used
                FROM execution_metrics
                WHERE conversation_id = :cid
            """),
            {"cid": conversation_id},
        )
        metrics_by_call: dict[str, dict] = {}
        for m in metrics_result.all():
            metrics_by_call[m[0]] = {
                "cost": float(m[1]) if m[1] else 0.0,
                "duration_ms": float(m[5]) if m[5] else 0,
                "models_used": m[6] or [],
            }

    turns: list[EvalTurn] = []
    current_user_msg: str | None = None
    current_response_parts: list[str] = []
    current_tool_calls: list[str] = []
    current_root_call_id: str | None = None

    def _flush_turn():
        nonlocal current_user_msg, current_response_parts, current_tool_calls, current_root_call_id
        if current_user_msg is not None:
            response_text = "\n\n".join(p for p in current_response_parts if p)
            metrics = metrics_by_call.get(current_root_call_id or "", {})
            model = ""
            if metrics.get("models_used"):
                models = metrics["models_used"]
                model = models[0] if isinstance(models, list) and models else str(models)
            turns.append(
                EvalTurn(
                    user_message=current_user_msg,
                    reference_response=response_text,
                    reference_tool_calls=list(dict.fromkeys(current_tool_calls)),
                    reference_cost=metrics.get("cost"),
                    reference_latency_ms=metrics.get("duration_ms"),
                    reference_model=model or None,
                )
            )
        current_user_msg = None
        current_response_parts = []
        current_tool_calls = []
        current_root_call_id = None

    for part in parts:
        seq, ptype, content, tool_name, call_id, parent_call_id, dur_ms, extra = part

        if ptype == "user" and not parent_call_id:
            _flush_turn()
            current_user_msg = content or ""
            continue

        if ptype == AGENT_TEXT_PART_TYPE and not parent_call_id and content:
            current_response_parts.append(content)
            if call_id and not current_root_call_id:
                current_root_call_id = call_id

        if ptype in ("tool_request", "sub_agent_request") and tool_name:
            current_tool_calls.append(tool_name)

    _flush_turn()

    dataset_id = f"eval_{conversation_id[:12]}"
    return EvalDataset(
        id=dataset_id,
        source_conversation_id=conversation_id,
        agent=conv[1] or "MainAgent",
        turns=turns,
    )


async def _extract_batch(engine, user_id: str, limit: int) -> list[EvalDataset]:
    """Extract datasets from multiple conversations for a user."""
    async with engine.connect() as conn:
        result = await conn.execute(
            text("""
                SELECT id
                FROM conversations
                WHERE user_id = :uid AND is_active = true
                ORDER BY updated_at DESC
                LIMIT :lim
            """),
            {"uid": user_id, "lim": limit},
        )
        conv_ids = [row[0] for row in result.all()]

    datasets = []
    for cid in conv_ids:
        try:
            ds = await _extract_single(engine, cid)
            if ds.turns:
                datasets.append(ds)
        except (ValueError, RuntimeError, KeyError) as e:
            print(f"  Skipping {cid}: {e}", file=sys.stderr)
    return datasets


async def main():
    parser = argparse.ArgumentParser(description="Extract eval datasets from conversation_parts")
    parser.add_argument("--conversation-id", help="Single conversation to extract")
    parser.add_argument("--user-id", help="Extract recent conversations for a user")
    parser.add_argument("--limit", type=int, default=20, help="Max conversations for batch extract")
    parser.add_argument("--output", required=True, help="Output JSON file path")
    parser.add_argument("--db-url", default=DEFAULT_DB_URL, help="Database URL")
    args = parser.parse_args()

    if not args.conversation_id and not args.user_id:
        parser.error("Either --conversation-id or --user-id is required")

    engine = create_async_engine(args.db_url)

    try:
        if args.conversation_id:
            dataset = await _extract_single(engine, args.conversation_id)
            output_data = dataset.model_dump(mode="json")
            print(f"Extracted {len(dataset.turns)} turns from {args.conversation_id}")
        else:
            datasets = await _extract_batch(engine, args.user_id, args.limit)
            output_data = [ds.model_dump(mode="json") for ds in datasets]
            total_turns = sum(len(ds.turns) for ds in datasets)
            print(f"Extracted {len(datasets)} conversations ({total_turns} turns) for user {args.user_id}")
    finally:
        await engine.dispose()

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(output_data, f, indent=2, default=str)

    print(f"Written to {args.output}")


if __name__ == "__main__":
    asyncio.run(main())
