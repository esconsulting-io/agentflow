#!/usr/bin/env python3
"""Simple test without sub-agents."""

import asyncio
import httpx
import json

async def test_simple_message():
    """Test with a simple message that shouldn't trigger sub-agents."""
    
    base_url = "http://localhost:8000"
    
    # Simple request that shouldn't need sub-agents
    payload = {
        "message": "Hello, how are you?",
        "history": [],
        "stream": False,
        "enabled_tools": [],  # No tools enabled
        "enable_retrieval": False,
        "enable_planning": False,
        "enable_reasoning": False,
        "enable_reflection": False
    }
    
    print("Testing simple message...")
    print("=" * 80)
    
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            response = await client.post(
                f"{base_url}/chat",
                json=payload
            )
            
            if response.status_code == 200:
                chunks = response.json()
                print(f"Total chunks: {len(chunks)}")
                
                # Look for LLM activity
                llm_activity = False
                master_response = ""
                
                for chunk in chunks:
                    stage = chunk.get('stage', '')
                    call_name = chunk.get('call_name', '')
                    content = chunk.get('content', '')
                    
                    # Check for LLM input
                    if stage == 'input' and isinstance(content, dict) and 'messages' in content:
                        llm_activity = True
                        print(f"✓ Found LLM input with {len(content['messages'])} messages")
                    
                    # Collect Master Agent response
                    if stage == 'result' and call_name == 'Master Agent' and isinstance(content, str):
                        master_response += content
                
                print(f"\nLLM activity detected: {llm_activity}")
                print(f"Master Agent responded: {'YES' if master_response else 'NO'}")
                
                if master_response:
                    print(f"Response preview: {master_response[:200]}...")
                else:
                    print("⚠️  No response from Master Agent!")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_simple_message()) 