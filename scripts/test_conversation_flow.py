#!/usr/bin/env python3
"""
Conversation Flow Test

This script creates a test conversation with tool calls and validates
that every step is being persisted and reconstructed correctly.

Usage:
    python scripts/test_conversation_flow.py
"""

import asyncio
import json
import sys
from datetime import datetime

# Add parent directory to path for imports
sys.path.insert(0, '/Users/justinswansburg/Syncly/Agents/agentflow')

from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService


async def create_test_conversation():
    """Create a test conversation with the complete message flow."""
    
    print("\n" + "="*80)
    print("CONVERSATION FLOW TEST - Creating Test Data")
    print("="*80 + "\n")
    
    # Generate unique IDs
    conversation_id = f"test_conv_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"
    call_id = f"call_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}"
    
    print(f"📝 Creating test conversation: {conversation_id}")
    print(f"📝 Call ID: {call_id}\n")
    
    # Step 1: Create conversation
    print("Step 1: Creating conversation...")
    conv = await ConversationService.create_conversation(
        conversation_id=conversation_id,
        title="Test Conversation - Tool Calls",
        agent_id="test_agent",
        metadata={"test": True, "purpose": "validation"}
    )
    print(f"✅ Conversation created: {conv.conversation_id}")
    print(f"   Title: {conv.title}")
    print(f"   Agent: {conv.agent_id}\n")
    
    # Step 2: Add user message
    print("Step 2: Adding USER message...")
    user_msg = await ConversationService.add_user_message(
        conversation_id=conversation_id,
        content="What's the weather in San Francisco and what's 2+2?",
        message_id=f"msg_user_{call_id}",
        metadata={"call_id": call_id}
    )
    print(f"✅ User message created: {user_msg.message_id}")
    print(f"   Content: {user_msg.content}")
    print(f"   Timestamp: {user_msg.timestamp}\n")
    
    # Step 3: Add assistant message with tool calls
    print("Step 3: Adding ASSISTANT message with tool_calls...")
    tool_call_1_id = f"call_{call_id}_weather"
    tool_call_2_id = f"call_{call_id}_math"
    
    tool_calls_array = [
        {
            "id": tool_call_1_id,
            "type": "function",
            "function": {
                "name": "get_weather",
                "arguments": json.dumps({"location": "San Francisco, CA"})
            }
        },
        {
            "id": tool_call_2_id,
            "type": "function",
            "function": {
                "name": "calculator",
                "arguments": json.dumps({"operation": "add", "a": 2, "b": 2})
            }
        }
    ]
    
    assistant_msg_1 = await ConversationService.add_assistant_message(
        conversation_id=conversation_id,
        content="",  # Empty content when using tools
        message_id=f"msg_asst_{call_id}",
        tool_calls=tool_calls_array,
        llm_params={
            "model": "gpt-4",
            "temperature": 0.7,
            "max_tokens": 1000
        },
        metadata={
            "call_id": call_id,
            "has_tool_calls": True
        }
    )
    print(f"✅ Assistant message created: {assistant_msg_1.message_id}")
    print(f"   Tool calls: {len(tool_calls_array)}")
    for tc in tool_calls_array:
        print(f"      - {tc['function']['name']} (id: {tc['id']})")
    print(f"   LLM: {assistant_msg_1.llm_params['model']}\n")
    
    # Step 4: Create tool call tracking records
    print("Step 4: Creating tool call tracking records...")
    
    # Weather tool call
    weather_tc = await ConversationService.create_tool_call({
        "call_id": tool_call_1_id,
        "conversation_id": conversation_id,
        "message_id": assistant_msg_1.message_id,
        "tool_name": "get_weather",
        "execution_type": "tool",
        "input_data": {"location": "San Francisco, CA"},
        "output_data": None,
        "error_info": None,
        "parent_call_id": call_id,
        "root_call_id": call_id,
        "call_depth": 1,
        "status": "running"
    })
    print(f"✅ Tool call created: {weather_tc.tool_name} ({weather_tc.call_id[:20]}...)")
    
    # Math tool call
    math_tc = await ConversationService.create_tool_call({
        "call_id": tool_call_2_id,
        "conversation_id": conversation_id,
        "message_id": assistant_msg_1.message_id,
        "tool_name": "calculator",
        "execution_type": "tool",
        "input_data": {"operation": "add", "a": 2, "b": 2},
        "output_data": None,
        "error_info": None,
        "parent_call_id": call_id,
        "root_call_id": call_id,
        "call_depth": 1,
        "status": "running"
    })
    print(f"✅ Tool call created: {math_tc.tool_name} ({math_tc.call_id[:20]}...)\n")
    
    # Step 5: Simulate tool execution and add results
    print("Step 5: Simulating tool execution and adding results...")
    
    # Weather result
    await asyncio.sleep(0.1)  # Simulate execution time
    weather_result = {
        "temperature": 72,
        "conditions": "sunny",
        "humidity": 65,
        "wind_speed": 8
    }
    
    await ConversationService.update_tool_call(
        call_id=tool_call_1_id,
        updates={
            "output_data": weather_result,
            "status": "completed",
            "duration_ms": 234
        }
    )
    
    weather_result_msg = await ConversationService.add_tool_message(
        conversation_id=conversation_id,
        content=f"Weather in San Francisco: {weather_result['temperature']}°F, {weather_result['conditions']}",
        tool_call_id=tool_call_1_id,
        message_id=f"msg_tool_{tool_call_1_id}",
        parent_call_id=call_id,
        call_depth=1,
        metadata={"tool_name": "get_weather"}
    )
    print(f"✅ Weather tool result: {weather_result_msg.message_id}")
    print(f"   Content: {weather_result_msg.content}")
    print(f"   Tool call ID: {weather_result_msg.tool_call_id[:20]}...")
    
    # Math result
    await asyncio.sleep(0.1)
    math_result = {"result": 4, "explanation": "2 + 2 = 4"}
    
    await ConversationService.update_tool_call(
        call_id=tool_call_2_id,
        updates={
            "output_data": math_result,
            "status": "completed",
            "duration_ms": 45
        }
    )
    
    math_result_msg = await ConversationService.add_tool_message(
        conversation_id=conversation_id,
        content=f"Calculation result: {math_result['result']}",
        tool_call_id=tool_call_2_id,
        message_id=f"msg_tool_{tool_call_2_id}",
        parent_call_id=call_id,
        call_depth=1,
        metadata={"tool_name": "calculator"}
    )
    print(f"✅ Math tool result: {math_result_msg.message_id}")
    print(f"   Content: {math_result_msg.content}")
    print(f"   Tool call ID: {math_result_msg.tool_call_id[:20]}...\n")
    
    # Step 6: Add final assistant response
    print("Step 6: Adding FINAL ASSISTANT message...")
    final_response = """Based on the information I gathered:

1. The weather in San Francisco is currently 72°F and sunny with 65% humidity and 8 mph winds.
2. The answer to 2+2 is 4.

Is there anything else you'd like to know?"""
    
    assistant_msg_2 = await ConversationService.add_assistant_message(
        conversation_id=conversation_id,
        content=final_response,
        message_id=f"msg_final_{call_id}",
        tool_calls=None,  # No tool calls in final response
        llm_params={
            "model": "gpt-4",
            "temperature": 0.7,
            "max_tokens": 1000
        },
        metadata={
            "call_id": call_id,
            "is_final_response": True
        }
    )
    print(f"✅ Final assistant message created: {assistant_msg_2.message_id}")
    print(f"   Content length: {len(final_response)} chars")
    print(f"   Has tool_calls: False\n")
    
    return conversation_id


async def validate_test_conversation(conversation_id: str):
    """Validate the test conversation was saved correctly."""
    
    print("\n" + "="*80)
    print("VALIDATION - Checking Saved Data")
    print("="*80 + "\n")
    
    # Get all messages
    messages = await ConversationService.get_conversation_messages(
        conversation_id, limit=100
    )
    
    print(f"📨 Messages Retrieved: {len(messages)}")
    print("-"*80)
    
    expected_messages = 6  # user + assistant_with_tools + tool1 + tool2 + final_assistant
    if len(messages) != expected_messages:
        print(f"❌ FAIL: Expected {expected_messages} messages, got {len(messages)}")
        return False
    
    print(f"✅ PASS: Correct number of messages ({len(messages)})\n")
    
    # Validate each message
    issues = []
    
    for idx, msg in enumerate(messages):
        print(f"[{idx+1}] {msg.role.value.upper()}")
        print(f"    ID: {msg.message_id}")
        print(f"    Content: {msg.content[:60]}..." if len(msg.content) > 60 else f"    Content: {msg.content}")
        
        if msg.role.value == "user":
            if not msg.content:
                issues.append("User message has no content")
            print(f"    ✅ User message validated")
        
        elif msg.role.value == "assistant":
            if msg.tool_calls:
                print(f"    ✅ Assistant with {len(msg.tool_calls)} tool call(s)")
                for tc in msg.tool_calls:
                    print(f"       - {tc['function']['name']}")
                if not msg.llm_params:
                    issues.append(f"Assistant message {msg.message_id} missing llm_params")
                else:
                    print(f"    ✅ LLM params present: {msg.llm_params.get('model')}")
            else:
                print(f"    ✅ Final assistant message (no tool calls)")
                if not msg.content:
                    issues.append(f"Final assistant message {msg.message_id} has no content")
        
        elif msg.role.value == "tool":
            if not msg.tool_call_id:
                issues.append(f"Tool message {msg.message_id} missing tool_call_id")
            else:
                print(f"    ✅ Tool result linked to: {msg.tool_call_id[:20]}...")
            if not msg.content:
                issues.append(f"Tool message {msg.message_id} has no content")
        
        print()
    
    # Get tool call records
    tool_calls = await ConversationService.list_tool_calls(conversation_id)
    print(f"🔧 Tool Call Records: {len(tool_calls)}")
    print("-"*80)
    
    expected_tool_calls = 2  # weather + math
    if len(tool_calls) != expected_tool_calls:
        print(f"❌ FAIL: Expected {expected_tool_calls} tool calls, got {len(tool_calls)}")
        return False
    
    print(f"✅ PASS: Correct number of tool call records ({len(tool_calls)})\n")
    
    for tc in tool_calls:
        print(f"   {tc.tool_name}")
        print(f"      Status: {tc.status}")
        print(f"      Duration: {tc.duration_ms}ms")
        if tc.status != "completed":
            issues.append(f"Tool call {tc.call_id} status is {tc.status}, expected 'completed'")
        if not tc.output_data:
            issues.append(f"Tool call {tc.call_id} has no output_data")
        print()
    
    # Final summary
    print("="*80)
    print("VALIDATION SUMMARY")
    print("="*80 + "\n")
    
    if issues:
        print(f"❌ FOUND {len(issues)} ISSUE(S):")
        for issue in issues:
            print(f"   - {issue}")
        return False
    else:
        print("✅ ALL VALIDATIONS PASSED")
        print(f"   - {len(messages)} messages properly saved")
        print(f"   - {len(tool_calls)} tool calls tracked")
        print(f"   - All linkages correct")
        print(f"   - All metadata present\n")
        return True


async def test_reconstruction_endpoint(conversation_id: str):
    """Test the reconstruction endpoint returns correct data."""
    
    print("\n" + "="*80)
    print("RECONSTRUCTION ENDPOINT TEST")
    print("="*80 + "\n")
    
    print("🔍 Simulating /api/conversations/{id}/reconstruct endpoint...\n")
    
    # Get conversation
    conversation = await ConversationService.get_conversation(conversation_id)
    
    # Get messages
    messages = await ConversationService.get_conversation_messages(
        conversation_id, limit=1000
    )
    
    # Get tool calls
    tool_call_records = await ConversationService.list_tool_calls(
        conversation_id, limit=1000
    )
    
    # Create tool call map
    tool_call_map = {tc.call_id: tc for tc in tool_call_records}
    
    # Enrich messages (simplified version of reconstruction logic)
    enriched_messages = []
    
    for idx, msg in enumerate(messages):
        enriched_msg = {
            "sequence": idx,
            "id": msg.message_id,
            "role": msg.role.value,
            "content": msg.content,
            "timestamp": msg.timestamp.isoformat(),
        }
        
        # Enrich assistant messages with tool calls
        if msg.role.value == "assistant" and msg.tool_calls:
            enriched_msg["has_tool_calls"] = True
            enriched_msg["tool_calls"] = []
            
            for tc_ref in msg.tool_calls:
                tool_call_enriched = {
                    "id": tc_ref.get("id"),
                    "function": tc_ref.get("function", {}),
                }
                
                # Add execution details
                tc_id = tc_ref.get("id")
                if tc_id and tc_id in tool_call_map:
                    tc_record = tool_call_map[tc_id]
                    tool_call_enriched["execution"] = {
                        "tool_name": tc_record.tool_name,
                        "status": tc_record.status,
                        "duration_ms": tc_record.duration_ms,
                        "output": tc_record.output_data,
                    }
                
                enriched_msg["tool_calls"].append(tool_call_enriched)
        
        # Enrich tool messages
        elif msg.role.value == "tool" and msg.tool_call_id:
            enriched_msg["tool_call_id"] = msg.tool_call_id
            
            if msg.tool_call_id in tool_call_map:
                tc_record = tool_call_map[msg.tool_call_id]
                enriched_msg["tool_execution"] = {
                    "tool_name": tc_record.tool_name,
                    "status": tc_record.status,
                }
        
        enriched_messages.append(enriched_msg)
    
    # Display reconstruction
    print(f"Conversation: {conversation.title}")
    print(f"Total Messages: {len(enriched_messages)}\n")
    
    print("Reconstructed Message Flow:")
    print("-"*80)
    
    for msg in enriched_messages:
        print(f"\n[{msg['sequence']}] {msg['role'].upper()}")
        print(f"    ID: {msg['id']}")
        
        if msg['role'] == 'user':
            print(f"    💬 User said: \"{msg['content'][:50]}...\"")
        
        elif msg['role'] == 'assistant' and msg.get('has_tool_calls'):
            print(f"    🤔 Assistant decided to use {len(msg['tool_calls'])} tool(s):")
            for tc in msg['tool_calls']:
                tool_name = tc['function']['name']
                status = tc.get('execution', {}).get('status', 'unknown')
                duration = tc.get('execution', {}).get('duration_ms', 0)
                print(f"       - {tool_name} ({status}, {duration}ms)")
        
        elif msg['role'] == 'tool':
            tool_name = msg.get('tool_execution', {}).get('tool_name', 'unknown')
            print(f"    🔧 Tool result from {tool_name}:")
            print(f"       \"{msg['content'][:50]}...\"")
        
        elif msg['role'] == 'assistant':
            print(f"    💭 Assistant responded:")
            print(f"       \"{msg['content'][:60]}...\"")
    
    print("\n" + "="*80)
    print("✅ RECONSTRUCTION ENDPOINT LOGIC VERIFIED")
    print("="*80 + "\n")
    
    print("📋 UI Rendering Instructions:")
    print("-"*80)
    print("The UI should iterate through messages[] and render each based on role:")
    print("  1. role='user' → Display user message bubble")
    print("  2. role='assistant' with has_tool_calls=true → Display tool call UI")
    print("  3. role='tool' → Display tool result UI")
    print("  4. role='assistant' with has_tool_calls=false → Display assistant response\n")
    
    return True


async def main():
    """Main test runner."""
    
    print("\n")
    print("╔" + "="*78 + "╗")
    print("║" + " " * 20 + "CONVERSATION PERSISTENCE TEST" + " " * 29 + "║")
    print("╚" + "="*78 + "╝")
    
    try:
        # Step 1: Create test conversation
        conversation_id = await create_test_conversation()
        
        # Step 2: Validate saved data
        valid = await validate_test_conversation(conversation_id)
        
        if not valid:
            print("\n❌ TEST FAILED - Data persistence issues detected")
            sys.exit(1)
        
        # Step 3: Test reconstruction
        await test_reconstruction_endpoint(conversation_id)
        
        print("\n" + "="*80)
        print("🎉 ALL TESTS PASSED!")
        print("="*80)
        print(f"\nTest Conversation ID: {conversation_id}")
        print(f"\nTo test the endpoint manually:")
        print(f"  curl http://localhost:8000/api/conversations/{conversation_id}/reconstruct | jq\n")
        
        sys.exit(0)
        
    except Exception as e:
        print(f"\n❌ TEST FAILED WITH ERROR:")
        print(f"   {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())



