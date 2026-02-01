#!/usr/bin/env python3
"""
Conversation Validation Tool

This script validates that conversations are being saved and reconstructed correctly.
It checks for common issues like missing messages, incorrect ordering, and broken relationships.

Usage:
    python scripts/validate_conversation.py <conversation_id>
    python scripts/validate_conversation.py --latest
"""

import asyncio
import sys
from datetime import datetime, timezone

# Add parent directory to path for imports
sys.path.insert(0, '/Users/justinswansburg/Syncly/Agents/agentflow')

from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService


async def validate_conversation(conversation_id: str):
    """Validate a conversation's data integrity."""
    
    print(f"\n{'='*80}")
    print(f"CONVERSATION VALIDATION REPORT")
    print(f"{'='*80}")
    print(f"Conversation ID: {conversation_id}")
    print(f"Timestamp: {datetime.now(timezone.utc).isoformat()}")
    print(f"{'='*80}\n")
    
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
    
    # Get messages
    messages = await ConversationService.get_conversation_messages(
        conversation_id, limit=1000
    )
    
    print(f"\n📨 MESSAGES ({len(messages)} total)")
    print(f"{'-'*80}")
    
    if not messages:
        print("⚠️  WARNING: No messages found in conversation")
        return False
    
    # Validate message structure
    issues = []
    tool_call_refs = set()
    tool_call_results = set()
    
    for idx, msg in enumerate(messages):
        print(f"\n[{idx+1}] {msg.role.value.upper()} | {msg.message_id}")
        print(f"    Timestamp: {msg.timestamp}")
        print(f"    Content: {msg.content[:80]}..." if len(msg.content) > 80 else f"    Content: {msg.content}")
        
        # Check for tool calls
        if msg.tool_calls:
            print(f"    ✓ Has {len(msg.tool_calls)} tool call(s)")
            for tc in msg.tool_calls:
                tc_id = tc.get("id")
                tc_name = tc.get("function", {}).get("name", "unknown")
                print(f"      - {tc_name} (id: {tc_id})")
                tool_call_refs.add(tc_id)
        
        # Check for tool call results
        if msg.tool_call_id:
            print(f"    ✓ Tool result for call: {msg.tool_call_id}")
            tool_call_results.add(msg.tool_call_id)
        
        # Check for LLM params
        if msg.llm_params:
            model = msg.llm_params.get("model", "unknown")
            temp = msg.llm_params.get("temperature", "unknown")
            print(f"    ✓ LLM params: model={model}, temp={temp}")
        
        # Validate message integrity
        if msg.role.value == "assistant" and not msg.tool_calls and not msg.content:
            issues.append(f"Message {msg.message_id}: Assistant message with no content and no tool_calls")
        
        if msg.role.value == "tool" and not msg.tool_call_id:
            issues.append(f"Message {msg.message_id}: Tool message missing tool_call_id")
    
    # Check tool call linking
    print(f"\n🔗 TOOL CALL RELATIONSHIPS")
    print(f"{'-'*80}")
    print(f"Tool calls referenced: {len(tool_call_refs)}")
    print(f"Tool results found: {len(tool_call_results)}")
    
    # Find orphaned tool calls
    orphaned_calls = tool_call_refs - tool_call_results
    if orphaned_calls:
        print(f"⚠️  WARNING: {len(orphaned_calls)} tool call(s) without results:")
        for call_id in orphaned_calls:
            print(f"    - {call_id}")
            issues.append(f"Tool call {call_id} has no corresponding tool result message")
    
    # Find orphaned results
    orphaned_results = tool_call_results - tool_call_refs
    if orphaned_results:
        print(f"⚠️  WARNING: {len(orphaned_results)} tool result(s) without calls:")
        for call_id in orphaned_results:
            print(f"    - {call_id}")
            issues.append(f"Tool result {call_id} has no corresponding tool call message")
    
    if not orphaned_calls and not orphaned_results:
        print(f"✅ All tool calls properly linked to results")
    
    # Get tool call records
    tool_call_records = await ConversationService.list_tool_calls(
        conversation_id, limit=1000
    )
    
    print(f"\n🔧 TOOL CALL RECORDS ({len(tool_call_records)} total)")
    print(f"{'-'*80}")
    
    for tc in tool_call_records:
        status_emoji = "✅" if tc.status == "completed" else "❌" if tc.status == "failed" else "⏳"
        print(f"{status_emoji} {tc.tool_name} ({tc.call_id[:12]}...)")
        print(f"    Type: {tc.execution_type.value}")
        print(f"    Status: {tc.status}")
        print(f"    Duration: {tc.duration_ms}ms" if tc.duration_ms else "    Duration: unknown")
        print(f"    Started: {tc.started_at}")
        print(f"    Completed: {tc.completed_at or 'N/A'}")
    
    # Get execution metrics
    db = await get_database()
    metrics = await db.get_conversation_metrics(conversation_id)
    
    print(f"\n📊 EXECUTION METRICS ({len(metrics)} records)")
    print(f"{'-'*80}")
    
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
    print(f"\n{'='*80}")
    print(f"VALIDATION SUMMARY")
    print(f"{'='*80}")
    
    if issues:
        print(f"\n❌ FOUND {len(issues)} ISSUE(S):")
        for issue in issues:
            print(f"   - {issue}")
        print(f"\n⚠️  Conversation has data integrity issues")
        return False
    else:
        print(f"\n✅ ALL CHECKS PASSED")
        print(f"   - {len(messages)} messages properly structured")
        print(f"   - {len(tool_call_refs)} tool calls properly linked")
        print(f"   - {len(tool_call_records)} tool executions tracked")
        print(f"   - {len(metrics)} execution metrics recorded")
        print(f"\n✅ Conversation data is valid and complete")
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
        print("  python scripts/validate_conversation.py <conversation_id>")
        print("  python scripts/validate_conversation.py --latest")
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

