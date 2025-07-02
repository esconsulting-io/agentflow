#!/usr/bin/env python3
"""Test with debug output to understand LLM turns."""

import asyncio
import httpx
import json
import logging

# Enable debug logging
logging.basicConfig(level=logging.DEBUG)

async def test_debug_turns():
    """Test with debug output."""
    
    base_url = "http://localhost:8000"
    
    # Test with minimal setup
    payload = {
        "message": "Can you grab our first salesforce account and tell me what it is?",
        "history": [],
        "stream": False,
        "enabled_tools": ["SalesforceAgent"],
        "enable_retrieval": False,
        "enable_planning": False,
        "enable_reasoning": False,
        "enable_reflection": False,
        "max_turns": 5  # Explicitly set max turns
    }
    
    print("Testing with debug output...")
    print("=" * 80)
    
    async with httpx.AsyncClient(timeout=60.0) as client:
        try:
            response = await client.post(
                f"{base_url}/chat",
                json=payload
            )
            
            if response.status_code == 200:
                chunks = response.json()
                print(f"Total chunks received: {len(chunks)}")
                
                # Look for key events
                llm_inputs = 0
                llm_results = 0
                tool_calls = 0
                tool_results = 0
                
                for i, chunk in enumerate(chunks):
                    stage = chunk.get('stage', '')
                    call_name = chunk.get('call_name', '')
                    content = chunk.get('content', '')
                    
                    # Track LLM inputs
                    if stage == 'input' and isinstance(content, dict) and 'messages' in content:
                        llm_inputs += 1
                        msg_count = len(content['messages'])
                        print(f"\n[{i}] LLM INPUT #{llm_inputs}: {msg_count} messages, call_name='{call_name}'")
                        # Show last message
                        if msg_count > 0:
                            last_msg = content['messages'][-1]
                            print(f"     Last message role: {last_msg.get('role')}")
                            if 'tool_calls' in last_msg:
                                print(f"     Has tool calls: {len(last_msg['tool_calls'])}")
                    
                    # Track LLM results
                    if stage == 'result' and call_name == 'llm':
                        llm_results += 1
                        print(f"\n[{i}] LLM RESULT #{llm_results}")
                        if isinstance(content, dict):
                            if 'content' in content:
                                print(f"     Has content: {len(str(content['content']))} chars")
                            if 'tool_calls' in content:
                                print(f"     Has tool calls: {len(content['tool_calls'])}")
                    
                    # Track tool calls
                    if stage == 'input' and isinstance(content, dict) and 'name' in content:
                        tool_calls += 1
                        print(f"\n[{i}] TOOL CALL #{tool_calls}: {content['name']}")
                    
                    # Track tool results
                    if stage == 'result' and isinstance(content, dict) and 'result' in content:
                        tool_results += 1
                        result_preview = str(content['result'])[:100]
                        print(f"\n[{i}] TOOL RESULT #{tool_results} from {call_name}: {result_preview}...")
                    
                    # Check for end chunks
                    if stage == 'end':
                        print(f"\n[{i}] END chunk from {call_name}")
                
                print("\n\n=== SUMMARY ===")
                print(f"LLM inputs: {llm_inputs}")
                print(f"LLM results: {llm_results}")
                print(f"Tool calls: {tool_calls}")
                print(f"Tool results: {tool_results}")
                
                # Check for MasterAgent text response
                master_response = ""
                for chunk in chunks:
                    if chunk.get('stage') == 'result' and chunk.get('call_name') == 'Master Agent' and isinstance(chunk.get('content'), str):
                        master_response += chunk.get('content', '')
                
                print(f"\nMasterAgent text response: {'YES' if master_response else 'NO'}")
                
                if not master_response and llm_inputs <= 1:
                    print("\n⚠️  Agent stopped after first LLM turn with tool calls!")
                    print("   This suggests the conversation loop is exiting prematurely")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_debug_turns()) 