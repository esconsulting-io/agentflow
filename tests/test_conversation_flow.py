#!/usr/bin/env python3
"""Test to see conversation flow."""

import asyncio
import httpx
import json

async def test_conversation_flow():
    """Test to see why MasterAgent isn't responding."""
    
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
        "enable_reflection": False
    }
    
    print("Testing conversation flow...")
    print("=" * 80)
    
    async with httpx.AsyncClient(timeout=60.0) as client:
        try:
            response = await client.post(
                f"{base_url}/chat",
                json=payload
            )
            
            if response.status_code == 200:
                chunks = response.json()
                
                # Track conversation flow
                llm_turns = []
                tool_calls = []
                final_responses = []
                
                for i, chunk in enumerate(chunks):
                    stage = chunk.get('stage', '')
                    call_name = chunk.get('call_name', '')
                    content = chunk.get('content', '')
                    
                    # Track LLM input chunks (conversation history) - fixed detection
                    if stage == 'input' and isinstance(content, dict) and 'messages' in content:
                        messages = content['messages']
                        llm_turns.append({
                            'chunk_index': i,
                            'call_name': call_name,  # Track the actual call_name
                            'message_count': len(messages),
                            'last_role': messages[-1]['role'] if messages else None,
                            'has_tool_calls': any('tool_calls' in m for m in messages)
                        })
                        
                        # Print last few messages
                        print(f"\n[Chunk {i}] LLM Turn {len(llm_turns)} (call_name={call_name}) - {len(messages)} messages")
                        for j, msg in enumerate(messages[-3:]):
                            role = msg.get('role', 'unknown')
                            content_preview = str(msg.get('content', ''))[:100]
                            if 'tool_calls' in msg:
                                tool_count = len(msg.get('tool_calls', []))
                                tool_names = [tc.get('function', {}).get('name', 'unknown') for tc in msg.get('tool_calls', [])]
                                print(f"  Message {j}: {role} - [HAS {tool_count} TOOL CALLS: {', '.join(tool_names)}]")
                            else:
                                print(f"  Message {j}: {role} - {content_preview}...")
                    
                    # Track tool calls
                    if stage == 'input' and isinstance(content, dict) and 'name' in content:
                        tool_calls.append({
                            'chunk_index': i,
                            'tool': content['name']
                        })
                        print(f"\n[Chunk {i}] Tool call to {content['name']}")
                    
                    # Track final responses
                    if isinstance(content, dict) and content.get('_is_final_response'):
                        final_responses.append({
                            'chunk_index': i,
                            'from': call_name,
                            'response': content.get('final_response', '')[:100] + '...'
                        })
                        print(f"\n[Chunk {i}] Final response from {call_name}")
                    
                    # Track tool responses in conversation
                    if stage == 'result' and isinstance(content, dict) and 'result' in content:
                        result_preview = str(content.get('result', ''))[:100]
                        print(f"\n[Chunk {i}] Tool result from {call_name}: {result_preview}...")
                
                # Summary
                print("\n\n=== SUMMARY ===")
                print(f"LLM turns: {len(llm_turns)}")
                print(f"Tool calls: {len(tool_calls)}")
                print(f"Final responses: {len(final_responses)}")
                
                # Check for MasterAgent response
                master_response = ""
                for chunk in chunks:
                    if chunk.get('stage') == 'result' and chunk.get('call_name') == 'Master Agent' and isinstance(chunk.get('content'), str):
                        master_response += chunk.get('content', '')
                
                print(f"\nMasterAgent response: {'YES' if master_response else 'NO'}")
                print(f"Response length: {len(master_response)} chars")
                
                if not master_response:
                    print("\n⚠️  MasterAgent made no response after sub-agent call!")
                    if len(llm_turns) == 1:
                        print("   Only 1 LLM turn detected - agent may have exited after tool call")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_conversation_flow()) 