#!/usr/bin/env python3
"""
Conversation Validation Tool

This script validates that conversations are being saved and reconstructed correctly.
It checks for common issues like missing messages, incorrect ordering, and broken relationships.

Usage:
    uv run python scripts/validate_conversation.py <conversation_id>
    uv run python scripts/validate_conversation.py --latest
"""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService


async def validate_conversation(conversation_id: str):
    """Validate a conversation's data integrity."""

    print(f"\n{'=' * 80}")
    print("CONVERSATION VALIDATION REPORT")
    print(f"{'=' * 80}")
    print(f"Conversation ID: {conversation_id}")
    print(f"Timestamp: {datetime.now(timezone.utc).isoformat()}")
    print(f"{'=' * 80}\n")

    # Get conversation
    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation:
        print(f"❌ FATAL: Conversation {conversation_id} not found in database")
        return False

    print(f"✅ Conversation found: {conversation.title or 'Untitled'}")
    print(f"   Agent ID: {conversation.agent_id}")
    print(f"   Created: {conversation.created_at}")
    print(f"   Updated: {conversation.updated_at}")
    print(f"   Active: {conversation.is_active}")

    # Get conversation parts (single source of truth)
    parts = await ConversationService.get_conversation_parts(conversation_id, limit=10000)

    print(f"\n🧩 CONVERSATION PARTS ({len(parts)} total)")
    print(f"{'-' * 80}")

    if not parts:
        print("⚠️  WARNING: No conversation parts found in conversation")
        return False

    issues: list[str] = []

    # Validate seq ordering and uniqueness
    sorted_parts = sorted(parts, key=lambda p: p.seq)
    seqs = [p.seq for p in sorted_parts]
    if seqs != sorted(seqs):
        issues.append("Parts are not monotonically ordered by seq")
    if len(seqs) != len(set(seqs)):
        issues.append("Duplicate seq values detected")

    # Validate parent_call_id references (parent_call_id should reference an existing call_id)
    call_ids = {p.call_id for p in parts if p.call_id}
    for p in parts:
        if p.parent_call_id and p.parent_call_id not in call_ids:
            issues.append(
                f"Part {p.part_id}: parent_call_id {p.parent_call_id} has no matching call_id in conversation"
            )

    # Summarize by type
    type_counts: dict[str, int] = {}
    for p in sorted_parts:
        type_counts[p.part_type] = type_counts.get(p.part_type, 0) + 1
    print("Type counts:", type_counts)

    # Print a brief timeline preview
    preview = sorted_parts[:40]
    for idx, p in enumerate(preview, start=1):
        content = (p.content or "").replace("\n", "\\n")
        content = content if len(content) <= 120 else content[:117] + "..."
        print(
            f"[{idx:02d}] seq={p.seq} type={p.part_type} part_id={p.part_id} "
            f"call_id={p.call_id or '—'} parent={p.parent_call_id or '—'} "
            f"tool={p.tool_name or '—'} status={p.status or '—'} content={content}"
        )

    # Get execution metrics
    db = await get_database()
    metrics = await db.get_conversation_metrics(conversation_id)

    print(f"\n📊 EXECUTION METRICS ({len(metrics)} records)")
    print(f"{'-' * 80}")

    total_tokens = 0
    total_cost = 0.0
    total_llm_calls = 0

    for metric in metrics:
        total_tokens += metric.total_tokens
        total_cost += metric.total_cost
        total_llm_calls += metric.llm_calls

    if metrics:
        print(f"Total tokens: {total_tokens:,}")
        print(f"Total cost: ${total_cost:.4f}")
        print(f"Total LLM calls: {total_llm_calls}")
        print(f"Average tokens per call: {total_tokens // total_llm_calls if total_llm_calls > 0 else 0:,}")
    else:
        print("⚠️  WARNING: No execution metrics found")

    # Summary
    print(f"\n{'=' * 80}")
    print("VALIDATION SUMMARY")
    print(f"{'=' * 80}")

    if issues:
        print(f"\n❌ FOUND {len(issues)} ISSUE(S):")
        for issue in issues:
            print(f"   - {issue}")
        print("\n⚠️  Conversation has data integrity issues")
        return False
    else:
        print("\n✅ ALL CHECKS PASSED")
        print(f"   - {len(parts)} conversation parts properly structured")
        print(f"   - {len(metrics)} execution metrics recorded")
        print("\n✅ Conversation data is valid and complete")
        return True


async def get_latest_conversation():
    """Get the most recent conversation."""
    conversations = await ConversationService.list_conversations(limit=1)
    if conversations:
        return conversations[0].conversation_id
    return None


async def main():
    """Main entry point."""
    if len(sys.argv) < 2:
        print("Usage:")
        print("  uv run python scripts/validate_conversation.py <conversation_id>")
        print("  uv run python scripts/validate_conversation.py --latest")
        sys.exit(1)

    conversation_id = sys.argv[1]

    if conversation_id == "--latest":
        conversation_id = await get_latest_conversation()
        if not conversation_id:
            print("❌ No conversations found in database")
            sys.exit(1)
        print(f"Using latest conversation: {conversation_id}")

    valid = await validate_conversation(conversation_id)
    sys.exit(0 if valid else 1)


if __name__ == "__main__":
    asyncio.run(main())
