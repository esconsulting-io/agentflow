#!/usr/bin/env python3
"""Test with reflection enabled."""

import asyncio
import httpx
import json

async def test_with_reflection():
    """Test with reflection enabled to see if MasterAgent responds."""
    
    base_url = "http://localhost:8000"
    
    # Test with reflection enabled
    payload = {
        "message": "Can you grab our first salesforce account and tell me what it is?",
        "history": [],
        "stream": False,
        "enabled_tools": ["SalesforceAgent"],
        "enable_retrieval": False,
        "enable_planning": False,
        "enable_reasoning": False,
        "enable_reflection": True  # Enable reflection
    }
    
    print("Testing with reflection enabled...")
    print("=" * 80)
    
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            response = await client.post(
                f"{base_url}/chat",
                json=payload
            )
            
            if response.status_code == 200:
                chunks = response.json()
                
                # Look for MasterAgent response
                master_response = ""
                sub_agent_response = ""
                
                for chunk in chunks:
                    # Collect MasterAgent response
                    if chunk.get('stage') == 'result' and chunk.get('call_name') == 'Master Agent' and isinstance(chunk.get('content'), str):
                        master_response += chunk.get('content', '')
                    
                    # Collect SalesforceAgent final response
                    if isinstance(chunk.get('content'), dict) and chunk.get('content', {}).get('_is_final_response'):
                        sub_agent_response = chunk.get('content', {}).get('final_response', '')
                
                print("SalesforceAgent response:")
                print("-" * 40)
                print(sub_agent_response[:500] + "..." if len(sub_agent_response) > 500 else sub_agent_response)
                
                print("\n\nMasterAgent response:")
                print("-" * 40)
                print(master_response if master_response else "NO RESPONSE")
                
                # Check if MasterAgent mentions specific details
                has_details = any(detail in master_response.lower() for detail in [
                    'smith-sanders', '001o200000q4yhziaj', 'february', 'account'
                ])
                
                print(f"\n\nMasterAgent response includes account details: {has_details}")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_with_reflection()) 