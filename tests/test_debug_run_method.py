#!/usr/bin/env python3
"""Test with debug logging in the run method."""

import asyncio
import httpx
import json

# Monkey patch the BaseAgent run method to add debug logging
def patch_agent_for_debug():
    """Patch BaseAgent.run to add debug logging."""
    from framework.agents.base_agent import BaseAgent
    original_run = BaseAgent.run
    
    async def debug_run(self, message, conversation_id, message_id, history=None, parent_call_id=None, call_id=None, **kwargs):
        print(f"\n=== DEBUG: BaseAgent.run called ===")
        print(f"  Agent: {self.name}")
        print(f"  Message: {message}")
        print(f"  Conversation ID: {conversation_id}")
        print(f"  Capabilities:")
        print(f"    - enable_retrieval: {kwargs.get('enable_retrieval_override', self.config.enable_retrieval)}")
        print(f"    - enable_planning: {kwargs.get('enable_planning_override', self.config.enable_planning)}")
        print(f"    - enable_reasoning: {kwargs.get('enable_reasoning_override', self.config.enable_reasoning)}")
        print(f"    - enable_reflection: {kwargs.get('enable_reflection_override', self.config.enable_reflection)}")
        print(f"  Available tools: {len(self.list_tools())}")
        print(f"  kwargs: {list(kwargs.keys())}")
        print("=== Starting original run method ===\n")
        
        # Call original method
        async for chunk in original_run(self, message, conversation_id, message_id, history, parent_call_id, call_id, **kwargs):
            yield chunk
    
    BaseAgent.run = debug_run
    print("✓ Patched BaseAgent.run with debug logging")

async def test_debug_run():
    """Test with debug logging."""
    
    # Apply the patch
    patch_agent_for_debug()
    
    base_url = "http://localhost:8000"
    
    # Simple request
    payload = {
        "message": "Hello, how are you?",
        "history": [],
        "stream": False,
        "enabled_tools": [],
        "enable_retrieval": False,
        "enable_planning": False,
        "enable_reasoning": False,
        "enable_reflection": False
    }
    
    print("\nTesting with debug logging...")
    print("=" * 80)
    
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            print("Sending request...")
            response = await client.post(
                f"{base_url}/chat",
                json=payload
            )
            
            print(f"Response status: {response.status_code}")
            
            if response.status_code == 200:
                chunks = response.json()
                print(f"Got {len(chunks)} chunks")
                
                # Check if we got a response
                master_response = ""
                for chunk in chunks:
                    if chunk.get('stage') == 'result' and chunk.get('call_name') == 'Master Agent' and isinstance(chunk.get('content'), str):
                        master_response += chunk.get('content', '')
                
                if master_response:
                    print(f"\n✓ Master Agent responded: {master_response[:100]}...")
                else:
                    print("\n❌ No response from Master Agent")
                
            else:
                print(f"❌ Request failed with status {response.status_code}")
                
        except Exception as e:
            print(f"❌ Test failed with error: {e}")
            import traceback
            traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_debug_run()) 