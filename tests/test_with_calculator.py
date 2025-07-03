#!/usr/bin/env python3
"""Test with calculator tool enabled."""

import asyncio
import httpx
import json

async def test_with_calculator():
    """Test with calculator tool enabled."""
    
    base_url = "http://localhost:8000"
    
    # Enable calculator tool
    payload = {
        "message": "What is 2 + 2?",
        "history": [],
        "stream": False,
        "enabled_tools": ["calculator"],  # Enable calculator tool
        "enable_retrieval": False,
        "enable_planning": False,
        "enable_reasoning": False,
        "enable_reflection": False
    }
    
    print("Testing with calculator tool enabled...")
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
                
                # Look for activity
                calculator_used = False
                llm_activity = False
                master_response = ""
                
                for chunk in chunks:
                    stage = chunk.get('stage', '')
                    call_name = chunk.get('call_name', '')
                    content = chunk.get('content', '')
                    
                    # Check for calculator tool
                    if 'calculator' in str(call_name).lower() or (isinstance(content, dict) and content.get('name') == 'calculator'):
                        calculator_used = True
                        print(f"✓ Found calculator activity")
                    
                    # Check for LLM input
                    if stage == 'input' and isinstance(content, dict) and 'messages' in content:
                        llm_activity = True
                        msg_count = len(content['messages'])
                        print(f"✓ Found LLM input with {msg_count} messages")
                    
                    # Collect Master Agent response
                    if stage == 'result' and call_name == 'Master Agent' and isinstance(content, str):
                        master_response += content
                
                print(f"\nCalculator used: {calculator_used}")
                print(f"LLM activity: {llm_activity}")
                print(f"Master Agent responded: {'YES' if master_response else 'NO'}")
                
                if master_response:
                    print(f"Response: {master_response}")
                else:
                    print("\n⚠️  No response from Master Agent")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_with_calculator()) 